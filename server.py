#!/usr/bin/env python3
"""Local static file server + same-origin proxy for market data.

Browsers block direct client-side fetches to these providers (no CORS
headers), but server-to-server requests work fine. This server serves
index.html and proxies quotes on the page's behalf, so the browser only
ever talks to localhost (no CORS issue).

KOSPI uses Naver Finance instead of Yahoo: Yahoo's ^KS11 feed via the
unofficial chart API frequently stops updating for days at a time, while
Naver (a Korean provider) has genuinely live intraday data for domestic
indices.
"""
import ast
import hashlib
import hmac
import http.server
import json
import leader
import alignscan
import regime
import rsirule
import nbreak
import os
import re
import secrets
import socketserver
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", 8934))
YAHOO_HOSTS = ["https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"]
ALLOWED_RANGES = {"1d", "5d", "1mo", "2mo", "3mo", "6mo", "1y", "2y"}   # 2y: 종베 매크로 카드 일봉(1년 + 60일선)
ALLOWED_INTERVALS = {"1m", "2m", "5m", "15m", "1d"}

# --- Korea Investment & Securities (KIS) Open API: live per-stock signals ---
# Naver has no live per-stock investor-type flow (only settled prior-day data),
# but KIS's own "추정가집계"/program-trade endpoints update intraday.
KIS_APP_KEY = os.environ.get("KIS_APP_KEY", "")
KIS_APP_SECRET = os.environ.get("KIS_APP_SECRET", "")
KIS_BASE_URL = "https://openapi.koreainvestment.com:9443"
# KIS rate-limits how often a new access token may be issued (frequent
# re-issuance can trigger a usage restriction), and each token is valid for
# ~24h. Cache it on disk too, so a process restart (local dev reload, Render
# redeploy/spin-down) reuses the still-valid token instead of requesting a
# fresh one every time.
KIS_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".kis_token_cache.json")
_kis_token_cache = {"token": None, "expires_at": 0}
_kis_token_lock = threading.Lock()

# Render wipes the local disk on every new deploy, so KIS_TOKEN_FILE alone
# only survives a sleep/wake cycle, not a redeploy - and each redeploy that
# misses it re-issues a token, which is what was triggering KIS's SMS
# notices during active development (many deploys in one day). Render env
# vars, in contrast, are stored on the platform and are already present in
# os.environ on every fresh process, so reading them costs nothing extra;
# only *writing* a newly-issued token back needs a Render API call, done
# here so the next deploy (within the token's ~24h validity) can reuse it.
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")
RENDER_API_BASE = "https://api.render.com/v1"


def _render_set_env_var(key, value):
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return
    try:
        url = f"{RENDER_API_BASE}/services/{RENDER_SERVICE_ID}/env-vars/{key}"
        req = urllib.request.Request(
            url,
            data=json.dumps({"value": value}).encode(),
            method="PUT",
            headers={
                "Authorization": f"Bearer {RENDER_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception:
        pass  # persisting for next time is a bonus - never block on it


def _kis_load_cached_token():
    try:
        with open(KIS_TOKEN_FILE) as f:
            data = json.load(f)
        if data.get("token") and time.time() < data.get("expires_at", 0) - 300:
            return data
    except (OSError, ValueError):
        pass
    return None


def _kis_save_cached_token(token, expires_at):
    try:
        with open(KIS_TOKEN_FILE, "w") as f:
            json.dump({"token": token, "expires_at": expires_at}, f)
    except OSError:
        pass


def kis_get_token():
    now = time.time()
    with _kis_token_lock:
        if _kis_token_cache["token"] and now < _kis_token_cache["expires_at"] - 300:
            return _kis_token_cache["token"]

        env_token = os.environ.get("KIS_CACHED_TOKEN")
        env_expires_at = os.environ.get("KIS_CACHED_TOKEN_EXPIRES_AT")
        if env_token and env_expires_at:
            try:
                if now < float(env_expires_at) - 300:
                    _kis_token_cache["token"] = env_token
                    _kis_token_cache["expires_at"] = float(env_expires_at)
                    return env_token
            except ValueError:
                pass

        cached = _kis_load_cached_token()
        if cached:
            _kis_token_cache["token"] = cached["token"]
            _kis_token_cache["expires_at"] = cached["expires_at"]
            return cached["token"]

        body = json.dumps({
            "grant_type": "client_credentials",
            "appkey": KIS_APP_KEY,
            "appsecret": KIS_APP_SECRET,
        }).encode()
        req = urllib.request.Request(
            f"{KIS_BASE_URL}/oauth2/tokenP",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        token = data["access_token"]
        expires_at = now + int(data.get("expires_in", 86400))
        _kis_token_cache["token"] = token
        _kis_token_cache["expires_at"] = expires_at
        _kis_save_cached_token(token, expires_at)
        _render_set_env_var("KIS_CACHED_TOKEN", token)
        _render_set_env_var("KIS_CACHED_TOKEN_EXPIRES_AT", str(expires_at))
        return token


def kis_get(path, tr_id, params, retries=2):
    token = kis_get_token()
    url = f"{KIS_BASE_URL}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "appkey": KIS_APP_KEY,
        "appsecret": KIS_APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    })
    # KIS occasionally answers with a bare HTTP 5xx (no JSON body) under
    # load rather than an actual data problem - retry a couple of times
    # with a short backoff before giving up, so a momentary blip doesn't
    # surface as an error to the user.
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == retries:
                raise
            time.sleep(0.4 * (attempt + 1))

# --- 국내휴장일조회: 설날/추석 같은 평일 공휴일에 텔레그램 메시지를 쉬기 위함 ---
# KIS 공식 문서가 "당사 원장서비스와 연관되어 있어 가급적 1일 1회 호출 부탁
# 드립니다"라고 명시한 API라서, 하루 한 번만 조회하고 그날 자정(KST)까지는
# 캐시된 값을 재사용한다 (정시 발송 5번 + 30분 체크 ~20여 번이 전부 같은
# 캐시를 봄).
_holiday_cache = {"date": None, "is_trading_day": True}
_holiday_cache_lock = threading.Lock()


def is_krx_trading_day():
    date_str = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    with _holiday_cache_lock:
        if _holiday_cache["date"] == date_str:
            return _holiday_cache["is_trading_day"]
    is_trading = True  # 조회 실패 시 평소처럼 동작(실제 거래일에 조용해지는 것보다 안전)
    try:
        data = kis_get(
            "/uapi/domestic-stock/v1/quotations/chk-holiday",
            "CTCA0903R",
            {"BASS_DT": date_str, "CTX_AREA_NK": "", "CTX_AREA_FK": ""},
        )
        output = data.get("output")
        if isinstance(output, list):
            output = next((o for o in output if o.get("bass_dt") == date_str), output[0] if output else {})
        is_trading = (output or {}).get("opnd_yn") == "Y"
    except Exception:
        pass
    with _holiday_cache_lock:
        _holiday_cache["date"] = date_str
        _holiday_cache["is_trading_day"] = is_trading
    return is_trading


NAVER_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.naver.com"}
NAVER_QUOTE_URL = "https://polling.finance.naver.com/api/realtime/domestic/index/KOSPI"
# Investor-type codes in Naver's market trend payloads: 8000 개인, 9000 외국인
# (9001 = 외국인 기타, 키움 기준에선 뺌), and the institution sub-types below.
# 7000 is an always-zero placeholder and 7100 (기타법인) is its own bucket that
# the simplified 3-way view excludes.
INVESTOR_INSTITUTION = {"1000", "2000", "3000", "3100", "4000", "5000", "6000"}

# Market-wide (KOSPI/KOSDAQ) daily total trading value, last N trading days.
# trend/daily with a bigger pageSize - the
# per-investor-type buyPrice values already sum to the whole market's total
# 거래대금 for that day (verified against the real-time index quote's own
# accumulatedTradingValueRaw: matched within ~0.1%, the rest being normal
# snapshot-timing lag between the two calls).
NAVER_MARKET_TREND_URL = (
    "https://stock.naver.com/api/domestic/market/trend/daily"
    "?tradeType=KRX&marketType={market}&startIdx=0&pageSize={page_size}"
)
MARKET_TRADING_VALUE_CACHE_TTL = 20
_market_trading_value_cache = {"data": None, "ts": 0}
_market_trading_value_cache_lock = threading.Lock()


def _fetch_market_trading_value_history(market, days=8):
    url = NAVER_MARKET_TREND_URL.format(market=market, page_size=days)
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read())
    history = []
    for day in data.get("content") or []:
        total = sum(int(a.get("buyPrice", 0) or 0) for a in day.get("netAmounts", []))
        history.append({"date": day.get("bizdate"), "value": total})
    return history


def _fetch_market_trading_value():
    now = time.time()
    with _market_trading_value_cache_lock:
        cached = _market_trading_value_cache["data"]
        if cached and now - _market_trading_value_cache["ts"] < MARKET_TRADING_VALUE_CACHE_TTL:
            return cached
    result = {
        "kospi": _fetch_market_trading_value_history("KOSPI"),
        "kosdaq": _fetch_market_trading_value_history("KOSDAQ"),
    }
    # 지수 등락과 신용융자 잔고는 거래대금 표에 같이 보여주는 부가 정보 - 하나가 실패해도 표는 나오게 따로 감싼다.
    try:
        result["index"] = {"kospi": _fetch_index_closes("KOSPI"), "kosdaq": _fetch_index_closes("KOSDAQ")}
    except Exception as e:
        result["index"] = {"error": str(e)}
    try:
        result["credit"] = _fetch_market_credit()
    except Exception as e:
        result["credit"] = {"error": str(e)}
    with _market_trading_value_cache_lock:
        _market_trading_value_cache["data"] = result
        _market_trading_value_cache["ts"] = now
    return result


# --- 지수 일봉 종가 (네이버 siseJson) / 신용융자 잔고 (금융투자협회 FreeSIS) ---
# 신용융자 잔고는 코스피(유가증권)/코스닥을 나눠 공표되고 하루 늦게(T+1) 나온다. FreeSIS 화면이 쓰는 조회
# 주소(키 불필요)를 호출한다 - 공식 API가 아니라 바뀔 수 있어 실패하면 표에서 "—"로 보이게 둔다.
# 응답 컬럼(추정, 합계 검증: TMPV2 = TMPV3 + TMPV4): TMPV1 날짜, TMPV2 합계, TMPV3 유가증권(코스피),
# TMPV4 코스닥 — 단위 백만원. 네이버 증시자금동향의 신용잔고(합계)와 약 1% 이내로 비슷하게 움직임.
KOFIA_CREDIT_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
CREDIT_CACHE_TTL = 1800
INDEX_CLOSES_CACHE_TTL = 60
_credit_cache = {"data": None, "ts": 0}
_index_closes_cache = {}
_market_extra_lock = threading.Lock()


def _fetch_index_closes(symbol, days=40):
    """{YYYYMMDD: 종가} - 오늘(장중)은 현재가. 네이버 siseJson 일봉."""
    now = time.time()
    with _market_extra_lock:
        hit = _index_closes_cache.get((symbol, days))
        if hit and now - hit[0] < INDEX_CLOSES_CACHE_TTL:
            return hit[1]
    end = datetime.now(timezone.utc) + timedelta(hours=9)
    start = end - timedelta(days=days)
    url = ("https://api.finance.naver.com/siseJson.naver?symbol=%s&requestType=1&timeframe=day&startTime=%s&endTime=%s"
           % (symbol, start.strftime("%Y%m%d"), end.strftime("%Y%m%d")))
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    import ast
    rows = ast.literal_eval(body.strip().replace("null", "None"))[1:]
    out = {str(r[0]): float(r[4]) for r in rows if r[4] is not None}
    with _market_extra_lock:
        _index_closes_cache[(symbol, days)] = (now, out)
    return out


# 2026-12-02: 금투협이 Render(해외) 요청에 응답하지 않는다(10초 시간 초과, 국내 맥에선 0.1초). 그래서 직접 짧게(4초) 묻고,
# 실패하면 1시간 동안은 직접 시도 없이 맥(credit_pull.py, 평일 예약 작업)이 data 브랜치에 올린 CSV를 읽는다(저장소 공개, 30분 캐시).
CREDIT_CSV_URL = "https://raw.githubusercontent.com/seanyang83/market-dashboard/data/data/credit.csv"
KOFIA_DIRECT_TIMEOUT = 4
KOFIA_DIRECT_RETRY = 3600
_kofia_direct = {"bad_until": 0.0, "last_error": None}
_credit_csv_cache = {"data": None, "ts": 0.0}


def _credit_csv():
    """{YYYYMMDD: {"kospi": 원, "kosdaq": 원}} - data 브랜치 data/credit.csv(단위 백만원)."""
    now = time.time()
    with _market_extra_lock:
        if _credit_csv_cache["data"] and now - _credit_csv_cache["ts"] < CREDIT_CACHE_TTL:
            return _credit_csv_cache["data"]
    req = urllib.request.Request(CREDIT_CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        lines = resp.read().decode("utf-8").splitlines()
    out = {}
    for line in lines[1:]:
        p = line.split(",")
        if len(p) >= 3 and p[0].isdigit():
            out[p[0]] = {"kospi": int(p[1]) * 1_000_000, "kosdaq": int(p[2]) * 1_000_000}
    with _market_extra_lock:
        _credit_csv_cache.update(data=out, ts=now)
    return out


def _kofia_credit_range(start, end):
    """{YYYYMMDD: {"kospi": 원, "kosdaq": 원}} - start~end(datetime) 구간. 금투협 직접 → 실패 시 data 브랜치 CSV."""
    if time.time() >= _kofia_direct["bad_until"]:
        try:
            return _kofia_credit_direct(start, end)
        except Exception as e:
            _kofia_direct.update(bad_until=time.time() + KOFIA_DIRECT_RETRY, last_error=str(e)[:100])
    s, e = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    return {d: v for d, v in _credit_csv().items() if s <= d <= e}


def _kofia_credit_direct(start, end):
    """금투협 FreeSIS 직접 조회. 구간이 길면 응답이 잘려서 호출 쪽이 90일 안팎으로 나눠 부른다."""
    body = json.dumps({"dmSearch": {
        "tmpV40": "1000000", "tmpV41": "1", "tmpV1": "D",
        "tmpV45": start.strftime("%Y%m%d"), "tmpV46": end.strftime("%Y%m%d"),
        "OBJ_NM": "STATSCU0100000070BO",
    }}).encode()
    req = urllib.request.Request(KOFIA_CREDIT_URL, data=body, headers={
        "Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
        "Referer": "https://freesis.kofia.or.kr/", "Origin": "https://freesis.kofia.or.kr",
    })
    with urllib.request.urlopen(req, timeout=KOFIA_DIRECT_TIMEOUT) as resp:
        data = json.loads(resp.read())
    out = {}
    for r in data.get("ds1") or []:
        try:
            out[str(r["TMPV1"])] = {"kospi": int(r["TMPV3"]) * 1_000_000, "kosdaq": int(r["TMPV4"]) * 1_000_000}
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _fetch_market_credit(days=40):
    """{YYYYMMDD: {"kospi": 원, "kosdaq": 원}} - 신용융자 잔고."""
    now = time.time()
    with _market_extra_lock:
        if _credit_cache["data"] and now - _credit_cache["ts"] < CREDIT_CACHE_TTL:
            return _credit_cache["data"]
    end = datetime.now(timezone.utc) + timedelta(hours=9)
    out = _kofia_credit_range(end - timedelta(days=days), end)
    if not out:
        raise ValueError("신용융자 잔고 데이터가 비어 있습니다")
    with _market_extra_lock:
        _credit_cache["data"], _credit_cache["ts"] = out, now
    return out


# --- MDD (종베 "MDD" 섹션): 올해 고점 대비 낙폭 - 지수 vs 신용융자 잔고, 코스피/코스닥 따로 ---
# MDD(Maximum Drawdown) = 고점 대비 가장 깊게 빠진 비율. 선은 매일의 "그날까지의 올해 최고점 대비 낙폭"이고
# 요약의 최대(MDD)는 그 선의 가장 깊은 값. 신용잔고는 하루 늦게 공표돼 마지막 날은 값이 없을 수 있다(None).
MDD_CACHE_TTL = 60
CREDIT_YTD_CACHE_TTL = 1800
_mdd_cache = {"data": None, "ts": 0}
_credit_ytd_cache = {"data": None, "ts": 0, "year": None}
_mdd_lock = threading.Lock()


def _fetch_credit_ytd(year, end):
    now = time.time()
    with _market_extra_lock:
        c = _credit_ytd_cache
        if c["data"] and c["year"] == year and now - c["ts"] < CREDIT_YTD_CACHE_TTL:
            return c["data"]
    ranges, s = [], datetime(year, 1, 1)
    while s <= end:
        e = min(s + timedelta(days=89), end)
        ranges.append((s, e))
        s = e + timedelta(days=1)
    with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
        parts = list(ex.map(lambda r: _kofia_credit_range(*r), ranges))
    out = {}
    for part in parts:
        out.update(part)
    if not out:
        raise ValueError("신용융자 잔고 데이터가 비어 있습니다")
    with _market_extra_lock:
        _credit_ytd_cache.update(data=out, ts=now, year=year)
    return out


_credit_win_cache = {"data": None, "ts": 0}


def _fetch_credit_window(days=430):
    """{YYYYMMDD: {"kospi": 원, "kosdaq": 원}} - 최근 days 달력일 신용융자 잔고(금투협 FreeSIS, 90일씩 나눠 병렬, 30분 캐시)."""
    now = time.time()
    with _market_extra_lock:
        c = _credit_win_cache
        if c["data"] and now - c["ts"] < CREDIT_YTD_CACHE_TTL:
            return c["data"]
    end = datetime.now(timezone.utc) + timedelta(hours=9)
    end = datetime(end.year, end.month, end.day)
    ranges, st = [], end - timedelta(days=days)
    while st <= end:
        e = min(st + timedelta(days=89), end)
        ranges.append((st, e))
        st = e + timedelta(days=1)
    with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
        parts = list(ex.map(lambda r: _kofia_credit_range(*r), ranges))
    out = {}
    for part in parts:
        out.update(part)
    if not out:
        raise ValueError("신용융자 잔고 데이터가 비어 있습니다")
    with _market_extra_lock:
        _credit_win_cache.update(data=out, ts=now)
    return out


def _drawdown_series(dates, values):
    """values: {YYYYMMDD: 값}. dates(전체 날짜축)에 맞춘 낙폭% 리스트(값 없는 날 None)와 요약."""
    dd, peak, peak_d, mdd, mdd_d, mdd_peak_d, last = [], None, None, 0.0, None, None, None
    for d in dates:
        v = values.get(d)
        if v is None:
            dd.append(None)
            continue
        if peak is None or v >= peak:
            peak, peak_d = v, d
        x = (v / peak - 1) * 100
        dd.append(round(x, 1))
        if x < mdd:
            mdd, mdd_d, mdd_peak_d = x, d, peak_d
        last = (d, x)
    return {"dd": dd, "peakDate": peak_d, "mdd": round(mdd, 1), "mddDate": mdd_d,
            "mddPeakDate": mdd_peak_d or peak_d, "now": round(last[1], 1) if last else None,
            "lastDate": last[0] if last else None}


def mdd_data():
    now = time.time()
    with _mdd_lock:
        if _mdd_cache["data"] and now - _mdd_cache["ts"] < MDD_CACHE_TTL:
            return _mdd_cache["data"]
    kst = _kst_now()
    year = kst.year
    end = datetime(kst.year, kst.month, kst.day)
    days = (end - datetime(year, 1, 1)).days + 5
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_ks = ex.submit(_fetch_index_closes, "KOSPI", days)
        f_kq = ex.submit(_fetch_index_closes, "KOSDAQ", days)
        f_cr = ex.submit(_fetch_credit_ytd, year, end)
        ks, kq, credit = f_ks.result(), f_kq.result(), f_cr.result()
    ymd = "%d0101" % year
    ks = {d: v for d, v in ks.items() if d >= ymd}
    kq = {d: v for d, v in kq.items() if d >= ymd}
    credit = {d: v for d, v in credit.items() if d >= ymd}
    dates = sorted(set(ks) | set(kq) | set(credit))
    data = {
        "asOf": kst.strftime("%m/%d %H:%M"), "dates": dates,
        "kospi": {"index": _drawdown_series(dates, ks),
                  "credit": _drawdown_series(dates, {d: v["kospi"] for d, v in credit.items()})},
        "kosdaq": {"index": _drawdown_series(dates, kq),
                   "credit": _drawdown_series(dates, {d: v["kosdaq"] for d, v in credit.items()})},
    }
    with _mdd_lock:
        _mdd_cache.update(data=data, ts=now)
    return data


# --- 코스피 당일 투자자별 순매수 추이 (키움 "당일추이"와 같은 데이터) ---
# 네이버 trend/time: 분 단위 누적 순매수. KRX와 NXT가 따로 내려와서 시각별로
# 합쳐야 키움(통합) 값과 맞는다 (11:06 실측: 개인 -871, 기관 +2,220 일치).
# 외국인은 9000만 센다 - 9001(외국인 기타)까지 넣으면 키움보다 ~72억 어긋남.
# startIdx가 페이지 번호. 처음 한 번만 하루치(pageSize 200, NXT는 08:00~20:00이라
# 200행을 넘을 수 있어 페이지를 넘겨 받음)를 받고 이후에는 최신 20행만 받아서
# 메모리의 기록에 이어붙인다.
FLOW_TREND_URL = (
    "https://stock.naver.com/api/domestic/market/trend/time"
    "?tradeType={trade_type}&marketType=KOSPI&startIdx={page}&pageSize={size}"
)
FLOW_TREND_CACHE_TTL = 60
_flow_trend = {"date": None, "rows": {"KRX": {}, "NXT": {}}, "result": None, "ts": 0}
_flow_trend_lock = threading.Lock()


def _flow_trend_fetch_page(trade_type, page, size):
    url = FLOW_TREND_URL.format(trade_type=trade_type, page=page, size=size)
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read())


def _flow_trend_row_values(row):
    t = {a["investorGubun"]: int(a["diffValue"]) for a in row.get("netAmounts", [])}
    return (
        t.get("8000", 0),
        t.get("9000", 0),
        sum(v for k, v in t.items() if k in INVESTOR_INSTITUTION),
    )


def _flow_trend_row_complete(row):
    """개인(8000)·외국인(9000) 항목이 모두 있는 행만 완성된 행으로 본다. 네이버가 최신 행을 채우는 중에
    일부 투자자 항목이 빠진 채 내려오면 0으로 읽혀 차트 끝점이 튄다(2026-10-19 15:06 NXT 개인·외국인이 0으로
    읽혀 합계가 KRX 단독 값으로 떨어짐)."""
    gubuns = {a.get("investorGubun") for a in row.get("netAmounts", [])}
    return "8000" in gubuns and "9000" in gubuns


def _flow_trend_refresh(trade_type):
    store = _flow_trend["rows"][trade_type]
    if not store:
        size = 200
        first = _flow_trend_fetch_page(trade_type, 0, size)
        pages = int(first.get("totalPages") or 1)
        contents = [first.get("content", [])]
        for p in range(1, pages):
            contents.append(_flow_trend_fetch_page(trade_type, p, size).get("content", []))
        rows = [r for c in contents for r in c]
    else:
        rows = _flow_trend_fetch_page(trade_type, 0, 20).get("content", [])
    # 시각 오름차순으로 넣으면서 직전 값과 비교해 이상한 행(누적값이 갑자기 0으로 떨어지는 행)은 건너뛴다.
    # 누적 순매수가 정확히 0으로 되돌아오는 일은 사실상 없으므로, 개인/외국인이 0이 됐는데 직전에는 10억원
    # 넘게 있었다면 불완전한 행으로 보고 다음 새로고침(이미 받은 최신 20행을 다시 덮어씀)에서 바로잡는다.
    for r in sorted((r for r in rows if r.get("time")), key=lambda r: (r["bizdate"], r["time"])):
        if not _flow_trend_row_complete(r):
            continue
        key = (r["bizdate"], r["time"])
        vals = _flow_trend_row_values(r)
        earlier = [k for k in store if k[0] == key[0] and k[1] < key[1]]
        if earlier:
            prev = store[max(earlier)]
            if any(vals[i] == 0 and abs(prev[i]) > 1_000_000_000 for i in (0, 1)):
                continue
        store[key] = vals


def _build_flow_trend():
    with _flow_trend_lock:
        now = time.time()
        if _flow_trend["result"] and now - _flow_trend["ts"] < FLOW_TREND_CACHE_TTL:
            return _flow_trend["result"]
        today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
        if _flow_trend["date"] != today:
            _flow_trend["date"] = today
            _flow_trend["rows"] = {"KRX": {}, "NXT": {}}
        for trade_type in ("KRX", "NXT"):
            _flow_trend_refresh(trade_type)

        stores = _flow_trend["rows"]
        latest = max((k[0] for st in stores.values() for k in st), default=None)
        if latest is None:
            raise ValueError("데이터 없음")
        times = sorted({k[1] for st in stores.values() for k in st if k[0] == latest})
        last = {"KRX": (0, 0, 0), "NXT": (0, 0, 0)}
        points = []
        for t in times:
            for tt in ("KRX", "NXT"):
                if (latest, t) in stores[tt]:
                    last[tt] = stores[tt][(latest, t)]
            total = [last["KRX"][i] + last["NXT"][i] for i in range(3)]
            points.append({
                "t": t,
                "individual": round(total[0] / 1e8, 1),
                "foreign": round(total[1] / 1e8, 1),
                "institution": round(total[2] / 1e8, 1),
            })
        result = {
            "date": latest,
            "points": points,
        }
        _flow_trend["result"] = result
        _flow_trend["ts"] = now
        return result


# Daily-close history (KOSPI index or any KRX stock code) via Naver's chart
# JSON API. Replaces the old sise_day.naver / sise_index_day.naver HTML
# pages: those were paginated at ~10 rows/page (15+ sequential requests to
# cover a 120-day MA) and Naver retired them outright - both now return
# HTTP 410 Gone (confirmed 2026-09-18) - so this is a hard requirement, not
# just a speed-up. A single request covers the whole lookback window here.
NAVER_SISEJSON_URL = "https://api.finance.naver.com/siseJson.naver"
HISTORY_LOOKBACK_DAYS = 300
HISTORY_CACHE_TTL = 60
_history_cache = {}  # symbol -> {"data": [...], "ts": epoch}
_history_cache_lock = threading.Lock()


def naver_daily_closes(symbol):
    now = time.time()
    with _history_cache_lock:
        cached = _history_cache.get(symbol)
        if cached and now - cached["ts"] < HISTORY_CACHE_TTL:
            return cached["data"]

    end_dt = datetime.now(timezone.utc) + timedelta(hours=9)
    start_dt = end_dt - timedelta(days=HISTORY_LOOKBACK_DAYS)
    params = {
        "symbol": symbol,
        "requestType": "1",
        "startTime": start_dt.strftime("%Y%m%d"),
        "endTime": end_dt.strftime("%Y%m%d"),
        "timeframe": "day",
    }
    url = f"{NAVER_SISEJSON_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    rows = ast.literal_eval(body.strip())
    closes = []
    for r in rows[1:]:
        date_str = str(r[0])
        item = {
            "date": f"{date_str[0:4]}-{date_str[4:6]}-{date_str[6:8]}",
            "close": float(r[4]),
        }
        # 고가·저가는 같은 응답에 이미 들어 있다(추가 요청 없음). /risk 변동성 표시용 — 기존 호출자는 close만 쓴다.
        try:
            hi, lo = float(r[2]), float(r[3])
            if hi > 0 and lo > 0:
                item["high"], item["low"] = hi, lo
        except (ValueError, TypeError, IndexError):
            pass
        closes.append(item)
    if len(closes) < 20:
        raise ValueError("insufficient history rows")

    with _history_cache_lock:
        _history_cache[symbol] = {"data": closes, "ts": now}
    return closes

# --- Single-stock checklist feature ---
NAVER_STOCK_SEARCH_URL = "https://ac.stock.naver.com/ac?q={query}&target=stock"
NAVER_STOCK_QUOTE_URL = "https://polling.finance.naver.com/api/realtime/domestic/stock/{code}"
NAVER_STOCK_INVESTOR_URL = (
    "https://stock.naver.com/api/domestic/detail/{code}/trend?tradeType=KRX&startIdx=0&pageSize=1"
)
STOCK_CODE_RE = re.compile(r"^[0-9A-Z]{6}$")

# Naver has no clean public "theme" API, so this is a small curated map of
# well-known large-caps to a representative domestic ETF (today's sector
# move) and US ETF (yesterday's close, via the existing Yahoo proxy) per
# theme. Anything not listed here just skips the theme/sector checklist
# items rather than guessing.
STOCK_THEMES = {
    "000660": {"name": "SK하이닉스", "theme": "반도체",
               "krProxy": {"code": "091160", "name": "KODEX 반도체"},
               "usProxy": {"symbol": "SOXX", "name": "iShares Semiconductor ETF"}},
    "005930": {"name": "삼성전자", "theme": "반도체",
               "krProxy": {"code": "091160", "name": "KODEX 반도체"},
               "usProxy": {"symbol": "SOXX", "name": "iShares Semiconductor ETF"}},
    "373220": {"name": "LG에너지솔루션", "theme": "2차전지",
               "krProxy": {"code": "305540", "name": "TIGER 2차전지테마"},
               "usProxy": {"symbol": "LIT", "name": "Global X Lithium & Battery Tech ETF"}},
    "006400": {"name": "삼성SDI", "theme": "2차전지",
               "krProxy": {"code": "305540", "name": "TIGER 2차전지테마"},
               "usProxy": {"symbol": "LIT", "name": "Global X Lithium & Battery Tech ETF"}},
    "247540": {"name": "에코프로비엠", "theme": "2차전지",
               "krProxy": {"code": "305540", "name": "TIGER 2차전지테마"},
               "usProxy": {"symbol": "LIT", "name": "Global X Lithium & Battery Tech ETF"}},
    "086520": {"name": "에코프로", "theme": "2차전지",
               "krProxy": {"code": "305540", "name": "TIGER 2차전지테마"},
               "usProxy": {"symbol": "LIT", "name": "Global X Lithium & Battery Tech ETF"}},
    "005380": {"name": "현대차", "theme": "자동차",
               "krProxy": {"code": "091180", "name": "KODEX 자동차"},
               "usProxy": {"symbol": "CARZ", "name": "First Trust Future Vehicles & Tech ETF"}},
    "000270": {"name": "기아", "theme": "자동차",
               "krProxy": {"code": "091180", "name": "KODEX 자동차"},
               "usProxy": {"symbol": "CARZ", "name": "First Trust Future Vehicles & Tech ETF"}},
    "035420": {"name": "NAVER", "theme": "인터넷/플랫폼",
               "krProxy": {"code": "315270", "name": "TIGER 200커뮤니케이션서비스"},
               "usProxy": {"symbol": "XLK", "name": "Technology Select Sector SPDR"}},
    "035720": {"name": "카카오", "theme": "인터넷/플랫폼",
               "krProxy": {"code": "315270", "name": "TIGER 200커뮤니케이션서비스"},
               "usProxy": {"symbol": "XLK", "name": "Technology Select Sector SPDR"}},
    "068270": {"name": "셀트리온", "theme": "바이오",
               "krProxy": {"code": "266420", "name": "KODEX 헬스케어"},
               "usProxy": {"symbol": "XBI", "name": "SPDR S&P Biotech ETF"}},
    "207940": {"name": "삼성바이오로직스", "theme": "바이오",
               "krProxy": {"code": "266420", "name": "KODEX 헬스케어"},
               "usProxy": {"symbol": "XBI", "name": "SPDR S&P Biotech ETF"}},
    "105560": {"name": "KB금융", "theme": "금융",
               "krProxy": {"code": "091170", "name": "KODEX 은행"},
               "usProxy": {"symbol": "XLF", "name": "Financial Select Sector SPDR"}},
    "055550": {"name": "신한지주", "theme": "금융",
               "krProxy": {"code": "091170", "name": "KODEX 은행"},
               "usProxy": {"symbol": "XLF", "name": "Financial Select Sector SPDR"}},
    "012450": {"name": "한화에어로스페이스", "theme": "방산",
               "krProxy": {"code": "449450", "name": "PLUS K방산"},
               "usProxy": {"symbol": "ITA", "name": "iShares U.S. Aerospace & Defense ETF"}},
    "079550": {"name": "LIG넥스원", "theme": "방산",
               "krProxy": {"code": "449450", "name": "PLUS K방산"},
               "usProxy": {"symbol": "ITA", "name": "iShares U.S. Aerospace & Defense ETF"}},
    "042660": {"name": "한화오션", "theme": "조선",
               "krProxy": {"code": "0115D0", "name": "KODEX 조선TOP10"}, "usProxy": None},
    "329180": {"name": "HD현대중공업", "theme": "조선",
               "krProxy": {"code": "0115D0", "name": "KODEX 조선TOP10"}, "usProxy": None},
    "090430": {"name": "아모레퍼시픽", "theme": "화장품",
               "krProxy": {"code": "228790", "name": "TIGER 화장품"}, "usProxy": None},
    "009150": {"name": "삼성전기", "theme": "IT부품 (MLCC·반도체 기판)",
               "krProxy": {"code": "266370", "name": "KODEX IT"},
               "usProxy": {"symbol": "SOXX", "name": "iShares Semiconductor ETF"}},
    "000810": {"name": "삼성화재", "theme": "보험",
               "krProxy": {"code": "140700", "name": "KODEX 보험"},
               "usProxy": {"symbol": "KIE", "name": "SPDR S&P Insurance ETF"}},
    "032830": {"name": "삼성생명", "theme": "보험",
               "krProxy": {"code": "140700", "name": "KODEX 보험"},
               "usProxy": {"symbol": "KIE", "name": "SPDR S&P Insurance ETF"}},
}

# --- 시장 등락 종목수 (코스피/코스닥 전체 체감 심리) ---
# KIS "국내업종 현재지수"[v1_국내주식-063] - 업종코드로 지수 자체를 조회하면
# (개별 종목이 아니라) 그 지수를 구성하는 전체 종목의 상승/보합/하락 집계도
# 같이 내려준다. 업종코드: 코스피 0001, 코스닥 1001.
MARKET_BREADTH_ISCD = {"kospi": "0001", "kosdaq": "1001"}
MARKET_BREADTH_CACHE_TTL = 20
_market_breadth_cache = {"data": None, "ts": 0}
_market_breadth_cache_lock = threading.Lock()


def _fetch_market_breadth_one(iscd):
    data = kis_get(
        "/uapi/domestic-stock/v1/quotations/inquire-index-price",
        "FHPUP02100000",
        {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": iscd},
    )
    out = data.get("output") or {}
    return {
        "up": int(out.get("ascn_issu_cnt", 0) or 0),
        "flat": int(out.get("stnr_issu_cnt", 0) or 0),
        "down": int(out.get("down_issu_cnt", 0) or 0),
        "limitUp": int(out.get("uplm_issu_cnt", 0) or 0),
        "limitDown": int(out.get("lslm_issu_cnt", 0) or 0),
    }


def _fetch_market_breadth():
    now = time.time()
    with _market_breadth_cache_lock:
        cached = _market_breadth_cache["data"]
        if cached and now - _market_breadth_cache["ts"] < MARKET_BREADTH_CACHE_TTL:
            return cached
    result = {name: _fetch_market_breadth_one(iscd) for name, iscd in MARKET_BREADTH_ISCD.items()}
    with _market_breadth_cache_lock:
        _market_breadth_cache["data"] = result
        _market_breadth_cache["ts"] = now
    return result


# --- 거래대금 순위 TOP10 ---
# KIS "거래량순위"[v1_국내주식-047] API, FID_BLNG_CLS_CODE="3"(거래금액순)으로
# 거래대금 기준 정렬. 최대 30건까지 지원(다음 조회 불가) — 사이트·텔레는 TOP10, 시트 스냅샷은 TOP20을 쓴다.
#
# 이 TR은 공식 문서상 FID_COND_MRKT_DIV_CODE가 "J"(KRX)/"NX"(NXT)만 지원하고
# "UN"(통합)은 빈 결과를 반환한다(program-trade-by-stock 등 다른 TR과 다름,
# 실측 확인함) - 그래서 KRX/NXT 두 번 조회해서 종목코드 기준으로 거래대금·
# 거래량을 합산한다. NXT 체결분을 빼먹으면 대형주(NXT 거래 비중이 큰 종목)일
# 수록 실제보다 낮게 나온다(삼성전자 실측 대비 약 56%로 확인됨).
VOLUME_RANK_CACHE_TTL = 20
VOLUME_RANK_MAX = 20   # 캐시에 두는 최대 순위(시트 스냅샷 TOP20)
_volume_rank_cache = {"data": None, "ts": 0}
_volume_rank_cache_lock = threading.Lock()

SIGN_DIR = {"1": "up", "2": "up", "3": "flat", "4": "down", "5": "down"}


def _fetch_volume_rank_rows(mrkt_div_code):
    data = kis_get(
        "/uapi/domestic-stock/v1/quotations/volume-rank",
        "FHPST01710000",
        {
            "FID_COND_MRKT_DIV_CODE": mrkt_div_code,
            "FID_COND_SCR_DIV_CODE": "20171",
            "FID_INPUT_ISCD": "0000",
            "FID_DIV_CLS_CODE": "0",
            "FID_BLNG_CLS_CODE": "3",
            "FID_TRGT_CLS_CODE": "111111111",
            # 자릿수 순서: 투자위험/경고/주의, 관리종목, 정리매매, 불성실공시,
            # 우선주, 거래정지, ETF, ETN, 신용주문불가, SPAC - 관리종목/거래정지/
            # ETF/ETN만 제외(2,6,7,8번째 자리 "1")하고 우선주 등은 그대로 포함.
            "FID_TRGT_EXLS_CLS_CODE": "0100011100",
            "FID_INPUT_PRICE_1": "",
            "FID_INPUT_PRICE_2": "",
            "FID_VOL_CNT": "",
        },
    )
    return data.get("output") or []


def _fetch_volume_rank(limit=10):
    """거래대금 상위 limit개(기본 10: 사이트·텔레·수급 점검). 캐시는 합산 결과 전체를 두고 잘라서 준다."""
    now = time.time()
    with _volume_rank_cache_lock:
        cached = _volume_rank_cache["data"]
        if cached and now - _volume_rank_cache["ts"] < VOLUME_RANK_CACHE_TTL:
            return cached[:limit]

    krx_rows = _fetch_volume_rank_rows("J")
    try:
        nxt_rows = _fetch_volume_rank_rows("NX")
    except Exception:
        nxt_rows = []  # NXT 조회 실패해도 KRX만으로는 계속 보여줌

    # 거래대금·거래량은 KRX+NXT 합산. 가격·등락률·방향은 KRX(정규장) 값을 우선 쓴다 —
    # NXT가 덮어쓰면 KRX 마감 후엔 종가가 아니라 시간외 가격이 보인다(KRX 행이 없을 때만 NXT 값).
    merged = {}
    for src, rows in (("krx", krx_rows), ("nxt", nxt_rows)):
        for r in rows:
            code = r.get("mksc_shrn_iscd")
            if not code:
                continue
            entry = merged.setdefault(code, {
                "name": r.get("hts_kor_isnm"), "price": 0.0,
                "sign": "3", "pct": 0.0, "tr_pbmn": 0, "vol": 0, "has_krx": False,
            })
            price = float(r.get("stck_prpr", 0) or 0)
            if src == "krx" or (not entry["has_krx"] and price > 0):
                entry["price"] = price
                entry["sign"] = r.get("prdy_vrss_sign", entry["sign"])
                entry["pct"] = abs(float(r.get("prdy_ctrt", 0) or 0))
                entry["has_krx"] = entry["has_krx"] or src == "krx"
            entry["tr_pbmn"] += int(r.get("acml_tr_pbmn", 0) or 0)
            entry["vol"] += int(r.get("acml_vol", 0) or 0)

    ranked = sorted(merged.items(), key=lambda kv: -kv[1]["tr_pbmn"])[:VOLUME_RANK_MAX]
    result = []
    for i, (code, e) in enumerate(ranked, start=1):
        dir_ = SIGN_DIR.get(e["sign"], "flat")
        result.append({
            "rank": i,
            "code": code,
            "name": e["name"],
            "price": e["price"],
            "changePct": e["pct"] if dir_ != "down" else -e["pct"],
            "dir": dir_,
            "tradingValue": e["tr_pbmn"],
            "volume": e["vol"],
        })

    with _volume_rank_cache_lock:
        _volume_rank_cache["data"] = result
        _volume_rank_cache["ts"] = now
    return result[:limit]


# --- 거래대금 TOP10 종목의 수급 체크(외국인·기관·프로그램 순매수) ---
# "조건 충족" = 당일 상승 + 외국인 순매수 + 기관 순매수 + 프로그램 순매수가 모두 +. 값은 종목 체크리스트가
# 쓰는 것과 같은 한투 TR(외국인/기관 = 투자자 가집계 investor-trend-estimate, 없으면 종목별 일별 수급의
# 오늘 행 / 프로그램 = program-trade-by-stock 통합). TOP10이 종목마다 호출 2번(=20번)이라 30초 캐시.
VOLUME_RANK_FLOWS_TTL = 30
_volume_rank_flows_cache = {"data": None, "ts": 0, "key": None}
_volume_rank_flows_lock = threading.Lock()


def _stock_flow_signs(code):
    """-> {"foreignQty","institutionQty","programNetAmount"} (없으면 None 값). 한 종목 호출 2~3번.
    종목 체크리스트(handle_stock_investor_live)와 같은 순서로 평일엔 시간과 상관없이 통합(UN) 일별 수급의
    오늘 행(investor_today_row, 캐시 공유)을 먼저 쓰고, 행이 없거나 값이 전부 0(집계 전 자리표시)이면 한투 가집계로
    돌아간다. 출처가 다르면 부호가 갈려 한쪽은 기관 -, 한쪽은 Hit 가 된다(2026-11-12 삼성전자 장 마감 직전:
    체크리스트는 일별 기관 -, 순위 Hit 는 가집계 기관 +. 2026-11-02 하이닉스: 가집계 외국인 +1,000주, 확정 -150,254주)."""
    out = {"foreignQty": None, "institutionQty": None, "programNetAmount": None}
    now = _kst_now()
    daily_first = now.weekday() < 5

    def from_daily():
        try:
            row = investor_today_row(code)
            if row and not all(int(row.get(k, 0) or 0) == 0 for k in ("frgn_ntby_qty", "orgn_ntby_qty", "prsn_ntby_qty")):
                out["foreignQty"] = int(row.get("frgn_ntby_qty", 0))
                out["institutionQty"] = int(row.get("orgn_ntby_qty", 0))
        except Exception:
            pass

    def from_estimate():
        try:
            data = kis_get("/uapi/domestic-stock/v1/quotations/investor-trend-estimate", "HHPTJ04160200",
                           {"MKSC_SHRN_ISCD": code})
            rows = data.get("output2") or []
            if rows:
                latest = max(rows, key=lambda r: int(r.get("bsop_hour_gb", 0) or 0))
                out["foreignQty"] = int(latest.get("frgn_fake_ntby_qty", 0))
                out["institutionQty"] = int(latest.get("orgn_fake_ntby_qty", 0))
        except Exception:
            pass

    for fetch in ((from_daily, from_estimate) if daily_first else (from_estimate, from_daily)):
        if out["foreignQty"] is None:
            fetch()
    try:
        data = kis_get("/uapi/domestic-stock/v1/quotations/program-trade-by-stock", "FHPPG04650101",
                       {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code})
        rows = data.get("output") or []
        if rows:
            out["programNetAmount"] = int(rows[0].get("whol_smtn_ntby_tr_pbmn", 0))
    except Exception:
        pass
    return out


_krx_close_cache = {}   # (code, yyyymmdd) -> (price, prev_close)
_krx_close_lock = threading.Lock()


def _krx_regular_close(code, date):
    """오늘 KRX 정규장 종가와 전일 종가 (price, prev) — 15:30 1분봉(종가 단일가 체결) 기준. 실패 시 None.
    한투 현재가·일봉 종가는 16:00~18:00 시간외 단일가가 반영돼 계속 움직이므로 마감 기록용으로 쓰지 않는다."""
    key = (code, date)
    with _krx_close_lock:
        if key in _krx_close_cache:
            return _krx_close_cache[key]
    data = kis_get(
        "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": "153000",
         "FID_INPUT_DATE_1": date, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""},
    )
    bars = [r for r in (data.get("output2") or []) if r.get("stck_bsop_date") == date and r.get("stck_cntg_hour")]
    if not bars:
        return None
    last = max(bars, key=lambda r: r["stck_cntg_hour"])
    if last["stck_cntg_hour"] != "153000":
        return None
    price = float(last.get("stck_prpr") or 0)
    daily = kis_get(
        "/uapi/domestic-stock/v1/quotations/inquire-daily-price", "FHKST01010400",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"},
    )
    rows = daily.get("output") or []
    if rows and isinstance(rows, dict):
        rows = rows.get("first") or []
    if not rows or rows[0].get("stck_bsop_date") != date:
        return None
    # 전일 종가 = 오늘 행의 종가 - 전일대비 (전일대비는 시간외 값과 같이 움직이므로 뺀 결과는 고정). 신규 상장처럼 일봉이 1행뿐이어도 된다.
    vrss = abs(float(rows[0].get("prdy_vrss") or 0)) * (-1 if rows[0].get("prdy_vrss_sign") in ("4", "5") else 1)
    prev = float(rows[0].get("stck_clpr") or 0) - vrss
    if price <= 0 or prev <= 0:
        return None
    res = (price, prev)
    with _krx_close_lock:
        _krx_close_cache[key] = res
    return res


# 거래대금 배수 = 오늘 거래대금 ÷ 직전 20거래일 평균 (2026-12-01, 시트 스냅샷 TOP20용).
# 네이버 일봉의 거래량×종가로 근사한다 — 과거 백필(build_volume_rank_history.py)과 같은 출처·같은 계산이라 서로 비교할 수 있다.
# 한투 순위의 거래대금(KRX+NXT 실제값)과는 다를 수 있다. 오늘 행이 없거나 직전 기록이 10일 미만이면 None.
TV_RATIO_DAYS = 20
_tv_ratio_cache = {}   # (code, yyyymmdd) -> ratio
_tv_ratio_lock = threading.Lock()


def _naver_tv_ratio(code, date):
    key = (code, date)
    with _tv_ratio_lock:
        if key in _tv_ratio_cache:
            return _tv_ratio_cache[key]
    start = (datetime.strptime(date, "%Y%m%d") - timedelta(days=50)).strftime("%Y%m%d")
    url = f"{NAVER_SISEJSON_URL}?symbol={code}&requestType=1&startTime={start}&endTime={date}&timeframe=day"
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    rows = [(str(r[0]), float(r[4]) * float(r[5])) for r in ast.literal_eval(body.strip().replace("null", "None"))[1:]
            if r[4] and r[5] is not None]
    if not rows or rows[-1][0] != date:
        return None
    prev = [tv for _, tv in rows[:-1]][-TV_RATIO_DAYS:]
    prev = [tv for tv in prev if tv > 0]
    if len(prev) < 10:
        return None
    ratio = round(rows[-1][1] / (sum(prev) / len(prev)), 2)
    with _tv_ratio_lock:
        _tv_ratio_cache[key] = ratio
    return ratio


def _fetch_volume_rank_flows(limit=10):
    rank = _fetch_volume_rank(limit)
    key = tuple(r["code"] for r in rank)
    now = time.time()
    with _volume_rank_flows_lock:
        c = _volume_rank_flows_cache
        if c["data"] and c["key"] == key and now - c["ts"] < VOLUME_RANK_FLOWS_TTL:
            return c["data"]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(lambda r: _stock_flow_signs(r["code"]), rank))
    flows = {}
    for r, f in zip(rank, results):
        vals = (f["foreignQty"], f["institutionQty"], f["programNetAmount"])
        known = all(v is not None for v in vals)
        flows[r["code"]] = {
            **f,
            "up": r["changePct"] > 0,
            "known": known,
            "pass": bool(known and r["changePct"] > 0 and all(v > 0 for v in vals)),
        }
    data = {"flows": flows, "asOf": (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%H:%M:%S")}
    with _volume_rank_flows_lock:
        _volume_rank_flows_cache.update(data=data, ts=now, key=key)
    return data


# --- 거래대금 순위 변화 페이지 (/rank, 2026-12-02) ---
# 원본은 사용자 구글 시트 `거래대금TOP10` 탭(11/03~ TOP10, 12/02~ TOP20; 한투 KRX+NXT 실제 거래대금, 마감 후 하루 한 번 기록).
# 시트의 Apps Script 웹 앱(sheets/snapshot.gs doGet, 키 = TELEGRAM_SUMMARY_KEY = 시트 SNAPSHOT_KEY)을 불러 읽는다. 서버는 저장하지 않는다.
# 웹 앱 주소는 환경변수 RANK_SHEET_URL 이 있으면 그것, 없으면 아래 기본값(키 없이는 forbidden 이라 공개 저장소에 둬도 된다).
RANK_SHEET_URL = (os.environ.get("RANK_SHEET_URL") or
                  "https://script.google.com/macros/s/AKfycbww_i0TpiZwMDguso2C26Yb8MHtK2P506OblQD8eRDYh0VNtFz8Ec9VWW-kxJVJ2Y9Qgg/exec")
RANK_CACHE_TTL = 600
_rank_cache = {"data": None, "ts": 0.0}
_rank_lock = threading.Lock()


def _rank_history():
    """-> {"days": [{"date", "rows": [{rank, code, name, price, pct, tv, foreign, inst, program, hit, ratio}]}], "fetchedAt"}"""
    now = time.time()
    with _rank_lock:
        if _rank_cache["data"] and now - _rank_cache["ts"] < RANK_CACHE_TTL:
            return _rank_cache["data"]
    if not RANK_SHEET_URL:
        raise ValueError("시트 웹 앱 주소(RANK_SHEET_URL)가 아직 설정되지 않았습니다")
    url = RANK_SHEET_URL
    if url.startswith("http"):
        url += ("&" if "?" in url else "?") + "key=" + urllib.parse.quote(TELEGRAM_SUMMARY_KEY)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:      # 구글이 googleusercontent 로 302 → urllib 이 따라간다
        d = json.loads(resp.read().decode("utf-8"))
    if d.get("error"):
        raise ValueError("시트 응답 오류: " + str(d["error"])[:80])

    def num(v):
        try:
            return None if v in ("", None) else float(v)
        except (TypeError, ValueError):
            return None

    def yn(v):
        return True if v == "Y" else False if v == "N" else None

    days = {}
    for r in d.get("rows") or []:
        try:
            rank = int(r.get("rank"))
        except (TypeError, ValueError):
            continue
        day = days.setdefault(str(r.get("date")), {})
        day[rank] = {"rank": rank, "code": str(r.get("code") or ""), "name": str(r.get("name") or ""),
                     "price": num(r.get("price")), "pct": num(r.get("pct")), "tv": num(r.get("tv")),
                     "foreign": yn(r.get("foreign")), "inst": yn(r.get("inst")), "program": yn(r.get("program")),
                     "hit": r.get("hit") == "Y", "ratio": num(r.get("ratio"))}
    out = {"days": [{"date": k, "rows": [v[x] for x in sorted(v)]} for k, v in sorted(days.items())],
           "fetchedAt": _kst_now().strftime("%m-%d %H:%M")}
    with _rank_lock:
        _rank_cache.update(data=out, ts=now)
    return out


# --- 종목 BPS 밸류에이션 (종베 종목 패널 "참고: BPS 밸류에이션", 2026-11-11) ---
# 박세익(KBS 열린토론 11/10): 내년 말 BPS x PBR 1배를 "순자산보다 싸게 거래되는 선"으로 본다. 올해 말 BPS는 네이버(FnGuide) 컨센서스에 있지만
# 내년·내후년은 없어서 BPS(말) = 전년 말 BPS + EPS - 배당 으로 굴린다(하이닉스 실제 2024·2025 BPS 대비 계산값이 3~4% 낮았음).
# 내년·내후년 EPS: 한투 종목추정실적(estimate-perform)이 주면 그걸 쓰고, 못 구하면 올해 컨센서스 EPS 동일로 가정(화면에서 직접 바꿀 수 있음).
# 이 함수는 재료만 주고 PBR/1배선 계산은 화면(index.html)이 한다(사용자가 EPS를 바꿔 보게).
VAL_CACHE_TTL = 1800
_val_cache = {}
_val_lock = threading.Lock()


def _vnum(v):
    """'569,344' / '3.48배' / '-' / '-12.5' -> float | None"""
    if v is None:
        return None
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    if not m or str(v).strip() in ("-", ""):
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _kis_estimates(code):
    """한투 종목추정실적 -> ({YYYY: {"eps","roe","ni"}}, raw). 응답 모양을 확인하기 전이라 방어적으로 읽는다(2026-11-11)."""
    data = kis_get("/uapi/domestic-stock/v1/quotations/estimate-perform", "HHKST668300C0", {"SHT_CD": code})
    o2, o3, o4 = data.get("output2"), data.get("output3"), data.get("output4")
    dts = o4 if isinstance(o4, dict) else (o4[0] if isinstance(o4, list) and o4 else {})
    years = [re.sub(r"\D", "", str(dts.get("dt%d" % i, "")))[:4] for i in range(1, 6)]

    def rowvals(rows, idx):
        if not isinstance(rows, list) or len(rows) <= idx or not isinstance(rows[idx], dict):
            return [None] * 5
        return [_vnum(rows[idx].get("data%d" % i)) for i in range(1, 6)]
    eps, roe, ni = rowvals(o3, 1), rowvals(o3, 5), rowvals(o2, 4)
    out = {}
    for i, y in enumerate(years):
        if y:
            out[y] = {"eps": eps[i], "roe": roe[i], "ni": ni[i]}
    return out, data


# --- 증권사 리포트에서 내년·내후년 EPS/BPS 읽기 (2026-11-11) ---
# 한투 종목추정실적은 SK하이닉스·삼성전자가 비어 있어(NAVER·기아만 값, 한국투자증권 1곳 추정) 못 쓰고, 네이버가 주는 증권사 리포트 PDF의 재무 표에서
# 연도별 EPS·BPS를 읽는다. 표 열 위치를 알 수 없으니 "전년 확정치(네이버 값)와 5% 안으로 맞는 숫자"를 기준점으로 삼아 그 뒤 숫자를 올해·내년·내후년으로 본다.
# 최근 리포트 여러 곳에서 읽어 이상치(중앙값의 0.65~1.35배 밖)를 빼고 중앙값을 쓴다. 읽는 데 곳당 1~2초라 백그라운드 스레드로 돌리고 종목별 하루 저장한다.
# pypdf 가 없으면(requirements.txt 를 못 설치한 경우 등) 이 기능만 꺼지고 나머지는 그대로다.
try:
    import pypdf as _pypdf
except ImportError:
    _pypdf = None
REP_MAX_REPORTS = 8
REP_MAX_AGE_DAYS = 75
REP_MAX_PDF_BYTES = 8 * 1024 * 1024
REP_MIN_SOURCES = 3
REP_TTL = {"done": 24 * 3600, "insufficient": 6 * 3600, "error": 1800}
_rep_cache = {}               # code -> {"ts", "state": pending|done|insufficient|error|unavailable, "data": {...}}
_rep_lock = threading.Lock()
_rep_sem = threading.Semaphore(1)   # 한 번에 한 종목만 읽는다(다른 요청이 밀리지 않게)
_NUMRUN_RE = re.compile(r"(?<![A-Za-z0-9])(EPS|BPS)(?:[ \t]*\([^)\n]{0,8}\)|[ \t]*원)?[ \t]+([\-\d(),.%][\-\d(),.% \t]*)")


def _clean_num(tok):
    t = tok.strip().replace(" ", "")
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").replace(",", "").replace("%", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def _row_numbers(run):
    """숫자 행 문자열 -> [float]. 글자 간격이 깨진 행('1 , 0 0 2 ,9 9 4')은 2칸 이상 공백을 열 구분으로 쓴다."""
    run = run.strip()
    toks = re.split(r"\s{2,}", run) if re.search(r"\d\s,|,\s\d", run) else run.split()
    out = []
    for t in toks:
        v = _clean_num(t)
        if v is not None:
            out.append(v)
    return out


def _parse_report_text(text, prior, anchor):
    """text: 리포트 전체 텍스트. prior/anchor: {"eps","bps"} 네이버의 전년 확정값·올해 컨센서스.
    -> {"eps": [올해, 내년, 내후년(없으면 None)], "bps": [...]} (못 읽은 지표는 키 없음)"""
    found = {}
    for m in _NUMRUN_RE.finditer(text):
        metric = m.group(1).lower()
        if metric in found or not prior.get(metric) or not anchor.get(metric):
            continue
        nums = _row_numbers(m.group(2))
        # 전년 확정치와 12% 안으로 맞는 열 중 가장 가까운 열을 기준점으로 삼는다(리포트는 지배주주·조정 기준이라 네이버와 몇 % 다를 수 있고,
        # 12%를 넘게 벌어진 이웃 열(전전년)이 걸리지 않도록 가장 가까운 열을 고른다).
        cands = sorted((abs(v / prior[metric] - 1), i) for i, v in enumerate(nums) if abs(v / prior[metric] - 1) < 0.12)
        for _, i in cands:
            tail = nums[i + 1:i + 4]
            if len(tail) < 2:
                continue
            if abs(tail[0] / anchor[metric] - 1) > 0.30:   # 올해 전망이 컨센서스와 너무 다르면 같은 행이 아니다
                continue
            found[metric] = (tail + [None, None, None])[:3]
            break
    return found


def _pdf_text(url):
    if _pypdf is None:
        raise RuntimeError("pypdf 없음")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read(REP_MAX_PDF_BYTES + 1)
    if len(body) > REP_MAX_PDF_BYTES:
        raise ValueError("PDF가 너무 큼")
    import io
    rd = _pypdf.PdfReader(io.BytesIO(body))
    return "\n".join((pg.extract_text() or "") for pg in list(rd.pages)[:16])


def _combine_reports(vals):
    """[값...] -> (중앙값, 사용 개수) | None. 중앙값의 0.65~1.35배 밖은 이상치로 뺀다."""
    vals = [v for v in vals if v is not None]
    if len(vals) < REP_MIN_SOURCES:
        return None
    med = sorted(vals)[len(vals) // 2] if len(vals) % 2 else (sorted(vals)[len(vals) // 2 - 1] + sorted(vals)[len(vals) // 2]) / 2
    if med <= 0:
        return None
    kept = [v for v in vals if 0.65 * med <= v <= 1.35 * med]
    if len(kept) < REP_MIN_SOURCES:
        return None
    k = sorted(kept)
    m = k[len(k) // 2] if len(k) % 2 else (k[len(k) // 2 - 1] + k[len(k) // 2]) / 2
    return m, len(kept)


def _collect_reports(code, prior, anchor, debug=False):
    """네이버 리포트 목록 -> PDF -> 표 읽기 -> 중앙값. 느리다(곳당 1~2초). -> data dict"""
    integ = _naver_get_json("https://m.stock.naver.com/api/stock/%s/integration" % code)
    today = _kst_now().date()
    items = []
    for r in (integ.get("researches") or []):
        try:
            age = (today - datetime.strptime(str(r.get("wdt")), "%Y%m%d").date()).days
        except ValueError:
            continue
        if age <= REP_MAX_AGE_DAYS:
            items.append(r)
        if len(items) >= REP_MAX_REPORTS:
            break
    details, t0 = [], time.time()
    for r in items:
        if time.time() - t0 > 75:
            break
        row = {"broker": r.get("bnm"), "date": str(r.get("wdt")), "title": r.get("tit")}
        try:
            d = _naver_get_json("https://m.stock.naver.com/api/research/company/%s" % r["id"])["researchContent"]
            url = d.get("attachUrl")
            if not url or not url.lower().endswith(".pdf"):
                raise ValueError("PDF 없음")
            parsed = _parse_report_text(_pdf_text(url), prior, anchor)
            row["parsed"] = parsed
        except Exception as e:
            row["error"] = str(e)[:60]
        details.append(row)
    out = {"asOf": _kst_now().strftime("%Y-%m-%d %H:%M"), "tried": len(details),
           "ok": [d for d in details if d.get("parsed", {}).get("eps")], "years": {}}
    for yi in (1, 2):      # 0=올해(검증용), 1=내년, 2=내후년
        e = _combine_reports([(d["parsed"].get("eps") or [None] * 3)[yi] for d in out["ok"]])
        b = _combine_reports([(d["parsed"].get("bps") or [None] * 3)[yi] for d in out["ok"]])
        out["years"][yi] = {"eps": e, "bps": b}
    out["brokers"] = [d["broker"] for d in out["ok"]]
    out["latest"] = max([d["date"] for d in out["ok"]] or [""])
    if debug:
        out["details"] = details
    out["ok"] = len(out["ok"])
    return out


def _reports_for(code, prior, anchor, debug=False):
    """리포트 기반 EPS/BPS 상태를 돌려준다. 저장된 게 없으면 백그라운드로 읽기 시작하고 {"state":"pending"}."""
    if _pypdf is None:
        return {"state": "unavailable"}
    now = time.time()
    with _rep_lock:
        c = _rep_cache.get(code)
        if c and c["state"] == "pending":
            return {"state": "pending"}
        if c and now - c["ts"] < REP_TTL.get(c["state"], 0) and not debug:
            return {"state": c["state"], **(c.get("data") or {})}
        _rep_cache[code] = {"ts": now, "state": "pending", "data": None}

    def work():
        with _rep_sem:
            try:
                data = _collect_reports(code, prior, anchor, debug)
                has = any(v["eps"] for v in data["years"].values())
                state = "done" if has else "insufficient"
            except Exception as e:
                data, state = {"error": str(e)[:80]}, "error"
            with _rep_lock:
                _rep_cache[code] = {"ts": time.time(), "state": state, "data": data}
    if debug:
        work()
        with _rep_lock:
            c = _rep_cache[code]
        return {"state": c["state"], **(c.get("data") or {})}
    threading.Thread(target=work, daemon=True).start()
    return {"state": "pending"}


def build_valuation(code, debug=False):
    """-> {name, confirmed:{period,bps}, anchor:{year,bps,eps,dps,roe}, prior:{year,bps,eps}, future:[{year,eps,source}], kis:{...}} (PBR 계산은 화면에서)"""
    now = time.time()
    with _val_lock:
        hit = _val_cache.get(code)
        if hit and now - hit[0] < VAL_CACHE_TTL and not debug:
            return hit[1]
    from concurrent.futures import ThreadPoolExecutor
    base = "https://m.stock.naver.com/api/stock/%s/" % code
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_ann = ex.submit(_naver_get_json, base + "finance/annual")
        f_qtr = ex.submit(_naver_get_json, base + "finance/quarter")
        f_int = ex.submit(_naver_get_json, base + "integration")
        ann, qtr, integ = f_ann.result(), f_qtr.result(), f_int.result()
    fi = (ann or {}).get("financeInfo") or {}
    cols = [(t.get("key"), t.get("isConsensus") == "Y") for t in fi.get("trTitleList", [])]
    rows = {r.get("title"): {k: _vnum(v.get("value")) for k, v in (r.get("columns") or {}).items()} for r in fi.get("rowList", [])}
    if not cols or "BPS" not in rows:
        raise ValueError("재무 데이터가 없는 종목입니다(ETF·신규상장 등)")
    est_years = [k for k, est in cols if est]
    act_years = [k for k, est in cols if not est]
    anchor_key = est_years[0] if est_years else None
    if anchor_key is None or rows["BPS"].get(anchor_key) is None:
        raise ValueError("올해 BPS 컨센서스가 없습니다")
    ay = int(anchor_key[:4])
    prior_key = act_years[-1] if act_years else None
    eps_a = rows["EPS"].get(anchor_key)
    dps_a = (rows.get("주당배당금") or {}).get(anchor_key)
    # 최근 확정 BPS: 분기 실적 중 마지막으로 값이 있는 확정 분기
    qi = (qtr or {}).get("financeInfo") or {}
    qcols = [(t.get("key"), t.get("isConsensus") == "Y") for t in qi.get("trTitleList", [])]
    qrows = {r.get("title"): {k: _vnum(v.get("value")) for k, v in (r.get("columns") or {}).items()} for r in qi.get("rowList", [])}
    confirmed = None
    for k, est in reversed(qcols):
        v = (qrows.get("BPS") or {}).get(k)
        if not est and v is not None:
            confirmed = {"period": "%s.%s" % (k[:4], k[4:6]), "bps": v}
            break
    if confirmed is None:
        b = _vnum(next((t.get("value") for t in integ.get("totalInfos", []) if t.get("code") == "bps"), None))
        if b is not None:
            confirmed = {"period": "최근", "bps": b}
    # 내년·내후년 EPS
    kis, kis_raw, kis_note = {}, None, None
    try:
        kis, kis_raw = _kis_estimates(code)
    except Exception as e:
        kis_note = str(e)[:120]
    # 한투 값을 믿어도 되는지: 네이버에 이미 있는 연도(확정·올해 추정)의 EPS와 5% 이내로 맞는지 본다
    checked = [y for y in kis if (rows["EPS"].get(y + "12") is not None and kis[y]["eps"] is not None)]
    kis_ok = bool(checked) and all(abs(kis[y]["eps"] / rows["EPS"][y + "12"] - 1) < 0.05 for y in checked if rows["EPS"][y + "12"])
    # 증권사 리포트(우선) -> 한투 추정 -> 올해 EPS 동일 가정
    prior_d = {"eps": rows["EPS"].get(prior_key) if prior_key else None, "bps": rows["BPS"].get(prior_key) if prior_key else None}
    rep = _reports_for(code, prior_d, {"eps": eps_a, "bps": rows["BPS"][anchor_key]}, debug)
    rep_years = (rep.get("years") or {}) if rep.get("state") == "done" else {}
    future = []
    for i in (1, 2):
        y = str(ay + i)
        r_eps = (rep_years.get(i) or rep_years.get(str(i)) or {}).get("eps")
        r_bps = (rep_years.get(i) or rep_years.get(str(i)) or {}).get("bps")
        e = (kis.get(y) or {}).get("eps") if kis_ok else None
        if r_eps:
            item = {"year": y, "eps": r_eps[0], "source": "reports", "n": r_eps[1], "brokerBps": r_bps[0] if r_bps else None}
        else:
            # 값이 없는 해는 직전 해 EPS를 그대로 이어받는다(내년이 리포트 값이면 내후년은 내년과 동일 가정)
            prev_eps = future[-1]["eps"] if future else eps_a
            item = {"year": y, "eps": e if e is not None else prev_eps, "source": "kis" if e is not None else "assumed",
                    "basis": "내년" if (future and e is None) else "올해"}
        item["roe"] = (kis.get(y) or {}).get("roe") if kis_ok else None
        future.append(item)
    out = {
        "code": code, "name": integ.get("stockName"), "asOf": _kst_now().strftime("%Y-%m-%d %H:%M"),
        "confirmed": confirmed,
        "anchor": {"year": str(ay), "bps": rows["BPS"][anchor_key], "eps": eps_a, "dps": dps_a, "roe": rows.get("ROE", {}).get(anchor_key)},
        "prior": ({"year": prior_key[:4], "bps": rows["BPS"].get(prior_key), "eps": rows["EPS"].get(prior_key)} if prior_key else None),
        "future": future,
        "kis": {"ok": kis_ok, "years": sorted(kis.keys()), "error": kis_note, "unverified": bool(kis) and not kis_ok},
        "reports": {k: rep.get(k) for k in ("state", "ok", "brokers", "latest", "asOf", "error") if rep.get(k) is not None},
    }
    if out["prior"] and out["prior"]["bps"] is not None and eps_a is not None:
        out["cross"] = {"rollBps": out["prior"]["bps"] + eps_a - (dps_a or 0)}   # 전년 BPS + 올해 EPS - 배당 (컨센서스 BPS와 비교용)
    if debug:
        out["kisRaw"] = kis_raw
        out["kisParsed"] = kis
        out["reportsDetail"] = rep
    elif rep.get("state") != "pending":      # 리포트를 읽는 중이면 저장하지 않는다(곧 다시 불러오므로)
        with _val_lock:
            _val_cache[code] = (now, out)
    return out


# --- 위기 상황판 (/crisis) ---
# 코스피 낙폭 위치·저점 차수·반등 체크리스트(60거래일 신저점 없음, 60일선 위)와 미국 신용 스프레드(FRED)를 한 번에 계산해 준다.
# 신용 스프레드는 "확산 여부 / 정점 이후 꺾임" 확인용으로만 쓴다(2026-11-10 검증: 미국발 위기 5/5 확산, 한국발(1997~98)은 0/2 —
# 벌어지지 않았다고 안전하다는 뜻이 아니고, 낙폭 깊이와도 무관). 검증은 BAA10Y(1986~)로 했고 하이일드·투자등급(ICE BofA)은
# FRED가 최근 3년만 줘서 참고용이다.
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=%s&cosd=%s"
FRED_CACHE_TTL = 6 * 3600
_fred_cache = {}   # series -> (ts, [(date, value)])
_fred_fail = {}    # series -> 마지막 실패 시각
_fred_lock = threading.Lock()
# 2026-12-14: FRED가 요청마다 9~10초 걸려(Render·맥 curl 모두) 8초 제한에 다 걸렸다 → 25초로 늘리고,
# 기록판·위기판이 쓰는 시리즈를 서버 시작 때와 5시간마다 미리 받아 둔다(사용자가 기다리지 않게).
FRED_TIMEOUT = 25
FRED_PREWARM = (("DGS2", "1999-01-01"), ("DFEDTAR", "1999-01-01"), ("DFEDTARU", "1999-01-01"), ("DGS10", "1999-01-01"),
                ("XTEXVA01KRM667S", "1998-01-01"), ("CPIAUCSL", "1997-01-01"), ("CPILFESL", "1997-01-01"), ("NASDAQCOM", "1999-01-01"),
                ("BAA10Y", "2025-01-01"), ("BAMLH0A0HYM2", "2025-01-01"), ("BAMLC0A0CM", "2025-01-01"))


def _fred_prewarm_loop():
    from concurrent.futures import ThreadPoolExecutor
    while True:
        def one(a):
            sid, st = a
            with _fred_lock:
                hit = _fred_cache.get(sid)
                if hit:   # 캐시를 지우지 않고 시각만 오래되게 해서 새로 받게 한다(실패하면 옛 값이 남는다)
                    _fred_cache[sid] = (0, hit[1])
                _fred_fail.pop(sid, None)
            try:
                _fetch_fred_series(sid, st)
            except Exception as e:
                print("[fred prewarm]", sid, e)
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(one, FRED_PREWARM))
        time.sleep(5 * 3600)
CRISIS_SPREAD_WIN = 65        # 확산 판정: 최근 65 관측 최저 대비
CRISIS_SPREAD_RISE = 0.6      # +0.6%p 이상이면 확산 (BAA10Y 1990~ 검증값)
CRISIS_RETRACE = 0.5          # 확산분의 50% 이상 되돌리면 "꺾임" (25%·33%는 가짜 신호가 더 많아 50% 채택)
CRISIS_ZIGZAG = 0.15          # 저점/반등 구분: 15% 반등·15% 재하락


_fut_daily_cache = {}   # 선물 심볼 -> (ts, [(거래일, 종가)])


def _fut_trade_date(ts, gmtoffset):
    """CME 선물 거래일. 미 동부 18시에 다음 거래일이 시작하므로 6시간을 더한 날짜."""
    return datetime.fromtimestamp(ts + gmtoffset + 6 * 3600, timezone.utc).date()


def _fut_prev_from_rows(rows, session):
    """rows에서 session 직전 거래일 종가. 그 봉의 종가가 비었거나 너무 오래됐으면 None."""
    prior = [r for r in rows if r[0] < session]
    if not prior or not prior[-1][1] or (session - prior[-1][0]).days > 6:
        return None
    return round(prior[-1][1], 4)


def futures_prev_close(symbol, meta):
    """선물(=F) 전일 종가. 야후 meta.previousClose가 새 거래일 초반에 하루 밀려 오는 일이 있어 일봉에서 구한다(§60). 못 구하면 None."""
    off = meta.get("gmtoffset", -18000)
    hit = _fut_daily_cache.get(symbol)
    if not hit or time.time() - hit[0] > 300:
        url = f"{YAHOO_HOSTS[0]}/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}?range=1mo&interval=1d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            r = json.loads(resp.read())["chart"]["result"][0]
        rows = [(_fut_trade_date(t, off), c) for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"])]
        hit = (time.time(), rows)
        _fut_daily_cache[symbol] = hit
    return _fut_prev_from_rows(hit[1], _fut_trade_date(meta["regularMarketTime"], off))


US2Y_URL = "https://api.stock.naver.com/marketindex/bond/US2YT=RR"
_us2y_cache = {}   # "quote" | "daily" -> (ts, data)


def _us2y_get(suffix=""):
    req = urllib.request.Request(US2Y_URL + suffix, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read())


def us2y_quote():
    """미국채 2년물 현재 값. 야후의 2년물 선물(2YY=F)은 거래가 거의 없어 실제 금리와 어긋나므로 네이버를 쓴다. 20초 캐시."""
    hit = _us2y_cache.get("quote")
    if hit and time.time() - hit[0] < 20:
        return hit[1]
    d = _us2y_get()
    price, chg = float(d["closePrice"]), float(d["fluctuations"])
    out = {"price": price, "prevClose": round(price - chg, 4), "time": int(datetime.fromisoformat(d["localTradedAt"]).timestamp())}
    _us2y_cache["quote"] = (time.time(), out)
    return out


_vkospi_cache = {}
_VK_KST = timezone(timedelta(hours=9))


def vkospi_quote():
    """VKOSPI(코스피200 변동성지수) 현재 값. 한투 업종 현재지수, 업종코드 0503(한투 idxcode.mst). 표시만 한다. 20초 캐시."""
    hit = _vkospi_cache.get("quote")
    if hit and time.time() - hit[0] < 20:
        return hit[1]
    data = kis_get("/uapi/domestic-stock/v1/quotations/inquire-index-price", "FHPUP02100000",
                   {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0503"})
    o = data.get("output") or {}
    price = float(o.get("bstp_nmix_prpr") or 0)
    if price <= 0:
        raise ValueError(f"VKOSPI 값 없음: {data.get('msg1')}")
    vrss = abs(float(o.get("bstp_nmix_prdy_vrss") or 0)) * (-1 if o.get("prdy_vrss_sign") in ("4", "5") else 1)
    out = {"price": price, "prevClose": round(price - vrss, 4)}
    _vkospi_cache["quote"] = (time.time(), out)
    return out


def vkospi_daily():
    """VKOSPI 일봉(오래된 순) [{t,o,h,l,c}]. 한투 업종 기간별 시세(FHKUP03500100)는 한 번에 100개까지라 날짜를 거슬러 4번 받는다. 10분 캐시."""
    hit = _vkospi_cache.get("daily")
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    rows, end = {}, datetime.now(_VK_KST).date()
    for _ in range(4):
        data = kis_get("/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice", "FHKUP03500100",
                       {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0503", "FID_PERIOD_DIV_CODE": "D",
                        "FID_INPUT_DATE_1": (end - timedelta(days=140)).strftime("%Y%m%d"), "FID_INPUT_DATE_2": end.strftime("%Y%m%d")})
        got = [r for r in (data.get("output2") or []) if r.get("stck_bsop_date")]
        if not got:
            break
        for r in got:
            d = r["stck_bsop_date"]
            try:
                c = float(r["bstp_nmix_prpr"])
                rows[d] = {"t": int(datetime.strptime(d + " 15:30", "%Y%m%d %H:%M").replace(tzinfo=_VK_KST).timestamp()),
                           "o": float(r.get("bstp_nmix_oprc") or c) or c, "h": float(r.get("bstp_nmix_hgpr") or c) or c,
                           "l": float(r.get("bstp_nmix_lwpr") or c) or c, "c": c}
            except (TypeError, ValueError):
                continue
        end = datetime.strptime(min(r["stck_bsop_date"] for r in got), "%Y%m%d").date() - timedelta(days=1)
    if not rows:
        raise ValueError("VKOSPI 일봉 없음")
    out = [rows[k] for k in sorted(rows)]
    _vkospi_cache["daily"] = (time.time(), out)
    return out


def us2y_daily():
    """미국채 2년물 일봉(오래된 순) [{t,o,h,l,c}]. 네이버는 한 번에 60개까지라 6쪽(약 1년 5개월)을 받는다. 10분 캐시."""
    hit = _us2y_cache.get("daily")
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    with ThreadPoolExecutor(max_workers=6) as ex:
        pages = list(ex.map(lambda p: _us2y_get(f"/prices?page={p}&pageSize=60"), range(1, 7)))
    rows = {}
    for r in (r for page in pages for r in page):
        day = r["localTradedAt"][:10]   # 미국 날짜. 시각은 14:30 UTC로 두어 한국 시간으로도 같은 날짜가 되게 한다
        try:
            rows[day] = {"t": int(datetime.fromisoformat(day + "T14:30:00+00:00").timestamp()), "o": float(r["openPrice"]),
                         "h": float(r["highPrice"]), "l": float(r["lowPrice"]), "c": float(r["closePrice"])}
        except (TypeError, ValueError):
            continue
    out = [rows[k] for k in sorted(rows)]
    if not out:
        raise ValueError("2년물 일봉이 비어 있습니다")
    _us2y_cache["daily"] = (time.time(), out)
    return out


def _fetch_fred_series(series, start="2025-01-01"):
    """FRED CSV -> [(YYYY-MM-DD, value)] (결측 '.' 제외). 6시간 캐시, 실패하면 오래된 캐시라도 돌려준다."""
    now = time.time()
    with _fred_lock:
        hit = _fred_cache.get(series)
        if hit and now - hit[0] < FRED_CACHE_TTL:
            return hit[1]
        # 최근에 실패했으면 2분간은 다시 시도하지 않는다(요청마다 대기하지 않게). 오래된 캐시가 있으면 그걸 쓴다.
        if now - _fred_fail.get(series, 0) < 120:
            if hit:
                return hit[1]
            raise RuntimeError("FRED 조회 실패(잠시 후 재시도)")
    try:
        # 주의: FRED는 파이썬 요청에 임의의 User-Agent("Mozilla/5.0", "market-dashboard/1.0" 등)를 달면 응답하지 않고
        # 붙잡는다(2026-11-10 확인). 기본 UA(Python-urllib)와 curl UA는 0.1초라서 헤더를 건드리지 않는다.
        req = urllib.request.Request(FRED_CSV_URL % (series, start))
        with urllib.request.urlopen(req, timeout=FRED_TIMEOUT) as resp:
            text = resp.read().decode("utf-8", errors="replace")
        out = []
        for line in text.strip().splitlines()[1:]:
            d, _, v = line.partition(",")
            try:
                out.append((d.strip(), float(v)))
            except ValueError:
                continue
        if len(out) < 100:
            raise ValueError("FRED rows too few")
    except Exception:
        with _fred_lock:
            _fred_fail[series] = time.time()
        if hit:
            return hit[1]
        raise
    with _fred_lock:
        _fred_cache[series] = (now, out)
    return out


def _spread_state(rows):
    """[(date, value)] -> 확산·꺾임 판정. 확산 = 최근 65관측 최저 대비 +0.6%p, 꺾임 = 확산분의 50% 되돌림."""
    if len(rows) < CRISIS_SPREAD_WIN + 5:
        return None
    vals = [v for _, v in rows]
    n = len(rows)
    last_d, last = rows[-1]
    base_now = min(vals[n - 1 - CRISIS_SPREAD_WIN:n - 1])
    rise = last - base_now
    # 최근 120관측 안에서 확산이 시작된 가장 최근 시점 찾기 -> 그 확산의 정점과 되돌림
    ep = None
    for i in range(max(CRISIS_SPREAD_WIN, n - 120), n):
        base = min(vals[i - CRISIS_SPREAD_WIN:i])
        if vals[i] - base >= CRISIS_SPREAD_RISE:
            if ep is None:
                ep = {"start": rows[i][0], "base": base, "peak": vals[i], "peakDate": rows[i][0]}
            if vals[i] > ep["peak"]:
                ep["peak"], ep["peakDate"] = vals[i], rows[i][0]
    out = {"asOf": last_d, "value": last, "base65": round(base_now, 2), "rise": round(rise, 2),
           "spreading": rise >= CRISIS_SPREAD_RISE, "episode": None, "retrace": None, "turned": False}
    if ep:
        span = ep["peak"] - ep["base"]
        retr = (ep["peak"] - last) / span if span > 0 else 0.0
        out["episode"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in ep.items()}
        out["retrace"] = round(retr, 2)
        out["turned"] = bool(retr >= CRISIS_RETRACE and ep["peakDate"] < last_d)
    return out


def _series_brief(rows):
    """참고용: 최신값, 올해 고점(날짜), 20관측 변화."""
    if not rows:
        return None
    last_d, last = rows[-1]
    year = [r for r in rows if r[0][:4] == last_d[:4]] or rows
    hi = max(year, key=lambda r: r[1])
    ch20 = last - rows[-21][1] if len(rows) > 21 else None
    return {"asOf": last_d, "value": last, "yearHigh": hi[1], "yearHighDate": hi[0],
            "chg20": round(ch20, 2) if ch20 is not None else None}


def _margin_state(closes, credit, peak_date):
    """신용융자 잔고 낙폭(MDD). 잔고 고점 = 최근 400일 최고, 낙폭 = 그날까지의 고점 대비. 지수와 같은 날짜축(지수 고점일~)으로 비교용 시계열도 준다.
    closes: {YYYYMMDD: 코스피 종가}, credit: {YYYYMMDD: {"kospi": 원, "kosdaq": 원}}, peak_date: 지수 고점 YYYYMMDD."""
    if not credit:
        return None
    cd = sorted(credit)
    cutoff = (datetime.strptime(cd[-1], "%Y%m%d") - timedelta(days=400)).strftime("%Y%m%d")
    out = {"asOf": "%s-%s-%s" % (cd[-1][:4], cd[-1][4:6], cd[-1][6:])}
    idx_dates = [d for d in sorted(closes) if d >= peak_date]
    base = closes.get(peak_date)
    for mk in ("kospi", "kosdaq"):
        vals = {d: credit[d][mk] for d in cd if d >= cutoff and credit[d].get(mk)}
        if len(vals) < 20:
            out[mk] = None
            continue
        dates = sorted(vals)
        dd = _drawdown_series(dates, vals)
        pk_d = dd["peakDate"]
        iso = lambda d: d and "%s-%s-%s" % (d[:4], d[4:6], d[6:])
        row = {"peakDate": iso(pk_d), "peakWon": vals[pk_d], "lastDate": iso(dd["lastDate"]), "lastWon": vals[dd["lastDate"]],
               "now": dd["now"], "mdd": dd["mdd"], "mddDate": iso(dd["mddDate"])}
        if mk == "kospi" and base:
            # 지수 고점일부터의 비교 시계열: 지수 낙폭 vs 신용잔고 낙폭(잔고는 자기 고점 대비)
            sd = [d for d in idx_dates if d >= dates[0]]
            cdd = dict(zip(dates, dd["dd"]))
            row["series"] = {"dates": [iso(d) for d in sd],
                             "index": [round((closes[d] / base - 1) * 100, 1) for d in sd],
                             "credit": [cdd.get(d) for d in sd]}
        out[mk] = row
    return out


# --- 기록판 (/record) ---
ISSUE_AFTER_DAYS = (5, 20, 60)   # 이슈일 종가 대비 N거래일 뒤 등락


def build_record_issues(issues, closes):
    """이슈 기록 + 지수 일봉 -> 화면용. issues: [{date, dir, title, ...}], closes: {YYYYMMDD: 종가}.
    이슈일이 휴장이면 그 뒤 첫 거래일을 기준일로 쓴다. chg = 기준일 등락(전일 종가 대비), after = 기준일 종가 대비 N거래일 뒤 등락(아직 안 지났으면 없음).
    endDate 가 있으면 span = 시작일 전일 종가 ~ endDate 이전 마지막 거래일 종가 등락."""
    ds = sorted(closes)
    out_issues = []
    for it in issues:
        try:
            want = it["date"].replace("-", "")
            i = next((k for k, d in enumerate(ds) if d >= want), None)
        except (KeyError, AttributeError):
            continue
        row = dict(it)
        row["base"] = row["chg"] = row["close"] = row["span"] = None
        row["after"] = {}
        if i is not None:
            c = closes[ds[i]]
            row["base"] = "%s-%s-%s" % (ds[i][:4], ds[i][4:6], ds[i][6:])
            row["close"] = c
            if i > 0:
                row["chg"] = round((c / closes[ds[i - 1]] - 1) * 100, 2)
            for n in ISSUE_AFTER_DAYS:
                if i + n < len(ds):
                    row["after"][str(n)] = round((closes[ds[i + n]] / c - 1) * 100, 1)
            end = (it.get("endDate") or "").replace("-", "")
            if end and i > 0:
                j = max((k for k, d in enumerate(ds) if d <= end), default=None)
                if j is not None and j >= i:
                    row["span"] = round((closes[ds[j]] / closes[ds[i - 1]] - 1) * 100, 1)
        out_issues.append(row)
    out_issues.sort(key=lambda r: r.get("date", ""))
    return {"asOf": "%s-%s-%s" % (ds[-1][:4], ds[-1][4:6], ds[-1][6:]) if ds else None,
            "closes": {"d": [int(d) for d in ds], "v": [round(closes[d], 2) for d in ds]},
            "issues": out_issues}


US_CYCLE_BASE = 2000   # 이 해부터 4년 주기로 센다(2000 대선 해, 2001 취임 첫해, 2002 중간선거 해, 2003 대선 전해)
US_CYCLE_NAMES = ("미국 대선 해", "미국 대통령 취임 첫해", "미국 중간선거 해", "미국 대선 전해")
US_CYCLE_ELECTION = (True, False, True, False)   # 그 해 11월에 연방선거가 있나


def _us_election_day(y):
    """미국 연방선거일 = 11월 첫 월요일의 다음 날(화요일). datetime 반환."""
    d = datetime(y, 11, 1)
    while d.weekday() != 0:
        d += timedelta(days=1)
    return d + timedelta(days=1)


def build_us_cycle(closes, this_year):
    """미국 대통령 4년 주기(대선 해 → 취임 첫해 → 중간선거 해 → 대선 전해)별 코스피 특징 + 앞으로 3년 달력. closes: {YYYYMMDD: 종가}.
    수익률은 전년 말 종가 대비, 2000년부터. 선거 후 수익은 선거일(한국 종가) 기준이라 선거 결과에 대한 첫 반응을 포함한다.
    각 자리의 기준(base)은 같은 기간(2000~작년)의 다른 세 자리 해 전체."""
    import bisect
    ds = sorted(closes)
    if not ds:
        return None
    ge = lambda s: bisect.bisect_left(ds, s)             # s 이상인 첫 인덱스(없으면 len)
    le = lambda s: bisect.bisect_right(ds, s) - 1        # s 이하인 마지막 인덱스
    ymd = lambda d: "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    pct = lambda a, b: round((a / b - 1) * 100, 1)
    pos_of = lambda y: (y - US_CYCLE_BASE) % 4

    def year_stats(y):
        a, b = ge("%d0101" % y), le("%d1231" % y)
        if a >= len(ds) or a < 1 or a > b or not ds[a].startswith(str(y)):
            return None
        base = closes[ds[a - 1]]
        months = []
        for m in range(1, 13):
            xs = [i for i in range(a, b + 1) if ds[i][4:6] == "%02d" % m]
            months.append(pct(closes[ds[xs[-1]]], closes[ds[xs[0] - 1]]) if xs else None)
        pk, mdd = base, 0.0
        for i in range(a, b + 1):
            v = closes[ds[i]]
            pk = max(pk, v)
            mdd = min(mdd, (v / pk - 1) * 100)
        low_i = min(range(a, b + 1), key=lambda i: closes[ds[i]])
        return {"a": a, "b": b, "base": base, "ret": pct(closes[ds[b]], base), "months": months, "maxDd": round(mdd, 1),
                "lowDate": ymd(ds[low_i]), "lowRet": pct(closes[ds[low_i]], base)}

    stats = {y: year_stats(y) for y in range(US_CYCLE_BASE, this_year + 1)}
    rows = {p: [] for p in range(4)}
    for y in range(US_CYCLE_BASE, this_year + 1):
        st = stats[y]
        if not st:
            continue
        p = pos_of(y)
        a, b, base = st["a"], st["b"], st["base"]
        row = {"year": y, "complete": y < this_year, "ret": st["ret"], "months": st["months"], "maxDd": st["maxDd"],
               "lowDate": st["lowDate"], "lowRet": st["lowRet"], "election": None, "electionDoy": None,
               "toElection": None, "pre3m": None, "toEnd": None, "daysAfter": None, "after": {}}
        row["curve"] = {"x": [datetime(int(ds[i][:4]), int(ds[i][4:6]), int(ds[i][6:])).timetuple().tm_yday for i in range(a, b + 1)],
                        "y": [pct(closes[ds[i]], base) for i in range(a, b + 1)]}
        if US_CYCLE_ELECTION[p]:
            el = _us_election_day(y)
            ie = ge(el.strftime("%Y%m%d"))
            row["election"], row["electionDoy"] = el.strftime("%Y-%m-%d"), el.timetuple().tm_yday
            if a <= ie <= b:
                row["toElection"] = pct(closes[ds[ie]], base)
                row["pre3m"] = pct(closes[ds[ie]], closes[ds[le((el - timedelta(days=91)).strftime("%Y%m%d"))]])
                row["toEnd"] = pct(closes[ds[b]], closes[ds[ie]])
                row["daysAfter"] = b - ie
                for m in (1, 3, 6, 12):
                    tt = (el + timedelta(days=int(30.4 * m))).strftime("%Y%m%d")
                    row["after"][str(m)] = pct(closes[ds[le(tt)]], closes[ds[ie]]) if tt <= ds[-1] else None
        rows[p].append(row)

    def base_of(p):
        ost = [stats[y] for y in range(US_CYCLE_BASE, this_year) if pos_of(y) != p and stats[y]]
        rets = sorted(x["ret"] for x in ost)
        months = []
        for m in range(12):
            vs = [x["months"][m] for x in ost if x["months"][m] is not None]
            months.append({"down": round(sum(1 for v in vs if v < 0) / len(vs), 2) if vs else None,
                           "mean": round(sum(vs) / len(vs), 1) if vs else None})
        return {"n": len(ost), "up": sum(1 for x in ost if x["ret"] > 0), "meanRet": round(sum(rets) / len(rets), 1) if rets else None,
                "medRet": round((rets[(len(rets) - 1) // 2] + rets[len(rets) // 2]) / 2, 1) if rets else None,
                "meanDd": round(sum(x["maxDd"] for x in ost) / len(ost), 1) if ost else None, "months": months}

    fwd = {}
    i0 = ge("%d0101" % US_CYCLE_BASE)
    for n, lab in ((63, "3"), (126, "6"), (252, "12")):
        xs = [closes[ds[i + n]] / closes[ds[i]] - 1 for i in range(i0, len(ds) - n)]
        if xs:
            fwd[lab] = {"up": round(sum(1 for v in xs if v > 0) / len(xs), 2), "mean": round(sum(xs) / len(xs) * 100, 1)}
    positions = [{"pos": p, "name": US_CYCLE_NAMES[p], "hasElection": US_CYCLE_ELECTION[p], "years": rows[p], "base": base_of(p)} for p in range(4)]
    upcoming = []
    for y in range(this_year, this_year + 3):
        p = pos_of(y)
        upcoming.append({"year": y, "pos": p, "name": US_CYCLE_NAMES[p], "isCurrent": y == this_year,
                         "election": _us_election_day(y).strftime("%Y-%m-%d") if US_CYCLE_ELECTION[p] else None,
                         "ref": [{"year": r["year"], "ret": r["ret"]} for r in rows[p] if r["complete"]]})
    return {"asOf": ymd(ds[-1]), "thisYear": this_year, "curPos": pos_of(this_year), "fwd": fwd, "positions": positions, "upcoming": upcoming}


# --- 기록판: 월별 장세(우라가미 4단계) ---
# 금리 방향(미국 2년물 3개월 변화 ±0.25%p 또는 연준 목표금리 변경, 둘 다 없으면 직전 방향 유지)과
# 실적 방향(한국 수출(달러, 계절조정) 전년 대비 3개월 평균이 3개월 전보다 나아졌는지)으로 판정한다.
#   금리↓·실적↑ 금융장세 / 금리↑·실적↑ 실적장세(그 3개월 안에 연준이 올렸으면 역금융) / 금리↑·실적↓ 역금융장세 / 금리↓·실적↓ 역실적장세
# 수출은 FRED 반영이 2~3개월 늦어, 아직 없는 달은 마지막 수출 값으로 판정하고 prov(잠정)로 표시한다.
REGIME_Y2_THR = 0.25
REGIME_NAMES = ("금융", "실적", "역금융", "역실적")


def _ym_add(m, n):
    y, mo = int(m[:4]), int(m[5:7]) - 1 + n
    return "%04d-%02d" % (y + mo // 12, mo % 12 + 1)


def build_regime_monthly(closes, y2, tar, taru, exports, today_ym):
    y2m = {}
    for d, v in y2:
        y2m.setdefault(d[:7], []).append(v)
    y2m = {k: sum(v) / len(v) for k, v in y2m.items()}   # 2년물 월평균
    ffm = {}
    for d, v in sorted(list(tar) + list(taru)):
        ffm[d[:7]] = v   # 월말 목표금리(상단)
    exm = {d[:7]: v for d, v in exports}
    yoy = {m: exm[m] / exm[_ym_add(m, -12)] - 1 for m in exm if exm.get(_ym_add(m, -12))}
    yoy3 = {m: sum(yoy[_ym_add(m, -i)] for i in range(3)) / 3 for m in yoy if all(_ym_add(m, -i) in yoy for i in range(3))}
    km = {}
    for d in sorted(closes):
        km[d[:4] + "-" + d[4:6]] = closes[d]
    ex_last = max(yoy3) if yoy3 else None
    def ff_at(m):
        k = m
        for _ in range(24):
            if k in ffm:
                return ffm[k]
            k = _ym_add(k, -1)
        return None
    out, rdir, m = [], None, "2000-01"
    while m <= today_ym:
        if m not in y2m:
            m = _ym_add(m, 1)
            continue
        e, prov = m, False
        if e not in yoy3 and ex_last and e > ex_last:
            e, prov = ex_last, True
        p3 = _ym_add(m, -3)
        d2 = y2m[m] - y2m[p3] if p3 in y2m else None
        f0, f3 = ff_at(m), ff_at(p3)
        fch = (f0 - f3) if f0 is not None and f3 is not None else 0.0
        if fch > 0 or (d2 is not None and d2 >= REGIME_Y2_THR):
            rdir = 1
        elif fch < 0 or (d2 is not None and d2 <= -REGIME_Y2_THR):
            rdir = -1
        elif rdir is None and d2 is not None:
            rdir = 1 if d2 > 0 else -1   # 첫 달은 기준을 못 넘어도 2년물 변화 부호로 시작
        emom = (yoy3[e] - yoy3[_ym_add(e, -3)]) if e in yoy3 and _ym_add(e, -3) in yoy3 else None
        reg = None
        if rdir is not None and emom is not None:
            imp = emom > 0
            if rdir < 0:
                reg = "금융" if imp else "역실적"
            else:
                reg = "실적" if imp and fch <= 0 else "역금융"
        prev_k = km.get(_ym_add(m, -1))
        out.append({
            "m": m, "regime": reg, "prov": prov, "rateDir": rdir,
            "y2": round(y2m[m], 2), "y2chg": None if d2 is None else round(d2, 2),
            "ff": f0, "ffchg": round(fch, 2),
            "exYoy": round(yoy3[e] * 100, 1) if e in yoy3 else None, "exMom": None if emom is None else round(emom * 100, 1), "exMonth": e,
            "kospi": km.get(m), "kret": round((km[m] / prev_k - 1) * 100, 1) if km.get(m) and prev_k else None,
        })
        m = _ym_add(m, 1)
    # 장세별 그달·이후 3·6개월 코스피 등락 평균(지난 자료 요약, 예측 아님)
    stats = {}
    for r in REGIME_NAMES:
        rows = [x for x in out if x["regime"] == r and not x["prov"]]
        def avg(n):
            vals = []
            for x in rows:
                a, b = km.get(x["m"]), km.get(_ym_add(x["m"], n))
                if a and b and _ym_add(x["m"], n) < today_ym:
                    vals.append(b / a - 1)
            return (round(sum(vals) / len(vals) * 100, 1), round(sum(1 for v in vals if v > 0) / len(vals) * 100)) if vals else (None, None)
        same = [x["kret"] for x in rows if x["kret"] is not None]
        runs = sum(1 for i, x in enumerate(out) if x["regime"] == r and (i == 0 or out[i - 1]["regime"] != r))
        a3, w3 = avg(3)
        a6, w6 = avg(6)
        stats[r] = {"months": len(rows), "runs": runs, "same": round(sum(same) / len(same), 1) if same else None,
                    "f3": a3, "w3": w3, "f6": a6, "w6": w6}
    return {"asOf": datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d"),
            "months": out, "stats": stats, "exLast": ex_last, "y2Thr": REGIME_Y2_THR}


def build_rates(closes, tar, taru, y10, cpi, core, ndq=None):
    """미국 금리와 코스피. closes: {YYYYMMDD: 코스피 종가}, tar: FRED DFEDTAR(목표금리, ~2008-12-15), taru: DFEDTARU(목표 상단, 2008-12-16~),
    y10: FRED DGS10 [(YYYY-MM-DD, %)], ndq: FRED NASDAQCOM(나스닥 종합 일별 종가, 미국 현지 날짜, FRED 반영이 며칠 늦음) 또는 None, cpi·core: FRED CPIAUCSL·CPILFESL(계절조정 지수, 월별) -> 전년 동월 대비 %.
    정책금리 = 목표금리(상단) 이어붙임. 물가는 해당 월 기준이라 발표(다음 달 중순)보다 앞선 값이니, 결정일에는 "직전 월" 물가를 쓴다. 사이클 = 같은 방향 결정을 365일 안에서 묶음(방향이 바뀌면 새 사이클)."""
    import bisect
    ds = sorted(closes)
    if not ds:
        return None
    ge = lambda s: bisect.bisect_left(ds, s)
    le = lambda s: bisect.bisect_right(ds, s) - 1
    nd = lambda s: s.replace("-", "")
    pct = lambda a, b: round((a / b - 1) * 100, 1)
    iso = lambda d: "%s-%s-%s" % (d[:4], d[4:6], d[6:])
    series = [r for r in tar if r[0] <= "2008-12-15"] + [r for r in taru if r[0] >= "2008-12-16"]
    if len(series) < 100 or len(y10) < 100:
        raise ValueError("금리 데이터가 부족합니다")
    events, prev = [], series[0][1]
    for d, v in series[1:]:
        if abs(v - prev) > 1e-9:
            events.append({"date": d, "delta": round(v - prev, 2), "rate": v, "from": prev})
            prev = v
    y10d = dict((nd(d), v) for d, v in y10)
    y10k = sorted(y10d)
    y10_at = lambda s: y10d[y10k[max(0, bisect.bisect_right(y10k, s) - 1)]]   # s 이하 마지막 값
    last_close = closes[ds[-1]]

    def yoy_series(rows):
        idx = dict((d[:7], v) for d, v in rows)
        out = {}
        for m in sorted(idx):
            p = "%d-%s" % (int(m[:4]) - 1, m[5:7])
            if p in idx:
                out[m] = round((idx[m] / idx[p] - 1) * 100, 2)
        return out
    cyoy, kyoy = yoy_series(cpi), yoy_series(core)
    prev_month = lambda iso_d: "%d-%02d" % (int(iso_d[:4]) - (1 if iso_d[5:7] == "01" else 0), 12 if iso_d[5:7] == "01" else int(iso_d[5:7]) - 1)
    cycles = []
    for e in events:
        dr = 1 if e["delta"] > 0 else -1
        c = cycles[-1] if cycles else None
        if c and c["dir"] == dr and (datetime.strptime(e["date"], "%Y-%m-%d") - datetime.strptime(c["last"], "%Y-%m-%d")).days <= 365:
            c["last"], c["n"], c["sum"], c["rateTo"] = e["date"], c["n"] + 1, round(c["sum"] + e["delta"], 2), e["rate"]
        else:
            cycles.append({"dir": dr, "first": e["date"], "last": e["date"], "n": 1, "sum": e["delta"], "rateFrom": e["from"], "rateTo": e["rate"]})
    for c in cycles:
        c["ongoing"] = c is cycles[-1] and (datetime.strptime(ds[-1], "%Y%m%d") - datetime.strptime(c["last"], "%Y-%m-%d")).days <= 365
        a = ge(nd(c["first"]))
        b = len(ds) - 1 if c["ongoing"] else le(nd(c["last"]))
        c["kospiRet"] = pct(closes[ds[b]], closes[ds[a]]) if a < len(ds) and b >= a else None
        pk, mdd = None, 0.0
        for i in range(a, b + 1):
            v = closes[ds[i]]
            pk = v if pk is None else max(pk, v)
            mdd = min(mdd, (v / pk - 1) * 100)
        c["maxDd"] = round(mdd, 1)
        c["y10Chg"] = round(y10_at(nd(ds[b]) if c["ongoing"] else nd(c["last"])) - y10_at(nd(c["first"])), 2)
        p0 = closes[ds[le(nd(c["first"]))]]
        d0 = datetime.strptime(c["first"], "%Y-%m-%d")
        c["pre3m"] = pct(p0, closes[ds[le((d0 - timedelta(days=91)).strftime("%Y%m%d"))]])
        c["after"] = {}
        for m in (1, 3, 6, 12):
            tt = (d0 + timedelta(days=int(30.4 * m))).strftime("%Y%m%d")
            c["after"][str(m)] = pct(closes[ds[le(tt)]], p0) if tt <= ds[-1] else None
        # 물가: 첫 결정 직전 월 ~ 마지막 결정 직전 월(진행 중이면 최신 월)
        m_a = prev_month(c["first"])
        m_b = max(cyoy) if c["ongoing"] else prev_month(c["last"])
        win = [(m, cyoy[m]) for m in sorted(cyoy) if m_a <= m <= m_b]
        c["cpiStart"] = cyoy.get(m_a)
        c["coreStart"] = kyoy.get(m_a)
        c["cpiStartMonth"] = m_a
        c["cpiEnd"] = cyoy.get(m_b)
        c["cpiEndMonth"] = m_b
        if win:
            pk_m, pk_v = max(win, key=lambda x: x[1])
            c["cpiPeak"] = {"month": pk_m, "v": pk_v}
        else:
            c["cpiPeak"] = None
        c["realStart"] = round(c["rateFrom"] - c["cpiStart"], 1) if c["cpiStart"] is not None else None
    # 월말 값(상관·구간 비교용)
    def month_end(m):
        o = {}
        for d in sorted(m):
            o[d[:6]] = m[d]
        return o
    kme, yme = month_end(closes), month_end(y10d)
    shift = lambda m, n: "%d%02d" % ((int(m[:4]) * 12 + int(m[4:]) - 1 + n) // 12, (int(m[:4]) * 12 + int(m[4:]) - 1 + n) % 12 + 1)
    months = [m for m in sorted(yme) if m >= "200001" and m in kme]

    def corr(a, b):
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        den = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5
        return round(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / den, 2) if den else None
    corrs = {}
    for n in (3, 6):
        xs, ys = [], []
        for m in months:
            p = shift(m, -n)
            if p in kme and p in yme:
                xs.append((kme[m] / kme[p] - 1) * 100)
                ys.append(yme[m] - yme[p])
        corrs[str(n)] = {"r": corr(xs, ys), "n": len(xs)}
    buckets = {"up": [], "flat": [], "down": []}
    for m in months:           # 3개월 비중복(3·6·9·12월 말) 구간, 10년물 ±0.3%p 기준
        if int(m[4:]) % 3:
            continue
        p = shift(m, -3)
        if p in kme and p in yme:
            dy = yme[m] - yme[p]
            buckets["up" if dy > 0.3 else "down" if dy < -0.3 else "flat"].append((kme[m] / kme[p] - 1) * 100)
    bk = {}
    for k, v in buckets.items():
        v2 = sorted(v)
        bk[k] = {"n": len(v), "mean": round(sum(v) / len(v), 1) if v else None, "median": round((v2[(len(v2) - 1) // 2] + v2[len(v2) // 2]) / 2, 1) if v else None,
                 "upRate": round(sum(1 for x in v if x > 0) / len(v), 2) if v else None}
    # 10년물 3개월 +0.7%p 이상 급등 에피소드
    hit = [m for m in months if shift(m, -3) in yme and yme[m] - yme[shift(m, -3)] >= 0.7]
    eps = []
    for m in hit:
        if eps and shift(eps[-1][-1], 1) == m:
            eps[-1].append(m)
        else:
            eps.append([m])
    episodes = []
    for e in eps:
        a, b = shift(e[0], -3), e[-1]
        episodes.append({"from": a, "to": b, "y10From": round(yme[a], 2), "y10To": round(yme[b], 2), "kospi": pct(kme[b], kme[a]),
                         "next3m": pct(kme[shift(b, 3)], kme[b]) if shift(b, 3) in kme else None})
    # 차트용: 정책금리 계단, 10년물 주간
    weekly = {}
    for d in y10k:
        if d >= "19990101":
            dd = datetime.strptime(d, "%Y%m%d").isocalendar()
            weekly[(dd[0], dd[1])] = d
    wk = [weekly[k] for k in sorted(weekly)]
    cur_rate = series[-1][1]
    return {"asOf": iso(ds[-1]), "policy": {"steps": [{"date": series[0][0], "rate": series[0][1]}] + [{"date": e["date"], "rate": e["rate"]} for e in events],
                                          "now": cur_rate, "nowDate": series[-1][0]},
            "y10": {"d": [int(d) for d in wk], "v": [y10d[d] for d in wk], "now": y10d[y10k[-1]], "nowDate": iso(y10k[-1])},
            "cpi": {"m": [m for m in sorted(cyoy) if m >= "2000-01"], "v": [cyoy[m] for m in sorted(cyoy) if m >= "2000-01"],
                    "core": [kyoy.get(m) for m in sorted(cyoy) if m >= "2000-01"], "now": cyoy[max(cyoy)], "coreNow": kyoy.get(max(cyoy)), "nowMonth": max(cyoy)},
            "events": events, "cycles": cycles, "corr": corrs, "buckets": bk, "episodes": episodes, "kospiNow": last_close,
            "ndq": ({"d": [int(nd(d)) for d, _ in ndq], "v": [round(v, 1) for _, v in ndq], "now": ndq[-1][1], "nowDate": ndq[-1][0]} if ndq else None)}


def build_crisis_status(closes, spreads, today, credit_bal=None):
    """closes: {YYYYMMDD: 종가}, credit_bal: 신용융자 잔고 {YYYYMMDD: {"kospi","kosdaq"}}(없으면 생략), spreads: {"BAA10Y": rows, "BAMLH0A0HYM2": rows, "BAMLC0A0CM": rows} (없으면 None), today: YYYYMMDD(KST)."""
    pts = sorted(closes.items())
    if len(pts) < 130:
        raise ValueError("코스피 일봉이 부족합니다")
    iso = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}"
    dates = [d for d, _ in pts]
    vals = [v for _, v in pts]
    n = len(pts)
    cutoff = (datetime.strptime(today, "%Y%m%d") - timedelta(days=400)).strftime("%Y%m%d")
    cand = [i for i in range(n) if dates[i] >= cutoff]
    pi = max(cand, key=lambda i: vals[i])
    peak = vals[pi]
    cur = vals[-1]
    out = {"today": iso(today), "last": {"date": iso(dates[-1]), "close": cur},
           "peak": {"date": iso(dates[pi]), "close": peak},
           "drawdown": round((cur / peak - 1) * 100, 2), "tradingDaysSincePeak": n - 1 - pi}
    # 하락 속도: 고점에서 -20/-30/-40% 처음 닿기까지 거래일
    speed = {}
    for pct in (20, 30, 40):
        hit = next((i for i in range(pi + 1, n) if vals[i] <= peak * (1 - pct / 100)), None)
        speed[str(pct)] = None if hit is None else {"days": hit - pi, "date": iso(dates[hit])}
    out["speed"] = speed
    out["curve"] = [round((vals[i] / peak - 1) * 100, 1) for i in range(pi, n)]  # 고점일부터 오늘까지 고점 대비 낙폭(%)
    # 저점 차수: 15% 반등으로 확정된 저점들 + 진행 중인 저점
    lows = []
    mode, lo, hi = "down", (pi, peak), (pi, peak)
    for i in range(pi + 1, n):
        v = vals[i]
        if mode == "down":
            if v < lo[1]:
                lo = (i, v)
            elif v >= lo[1] * (1 + CRISIS_ZIGZAG):
                lows.append({"i": lo[0], "v": lo[1], "reboundI": i, "reboundV": v})
                mode, hi = "up", (i, v)
        else:
            if v > hi[1]:
                hi = (i, v)
                lows[-1]["reboundI"], lows[-1]["reboundV"] = i, v
            elif v <= hi[1] * (1 - CRISIS_ZIGZAG):
                mode, lo = "down", (i, v)
    legs = []
    for k, l in enumerate(lows, start=1):
        legs.append({"n": k, "date": iso(dates[l["i"]]), "close": l["v"], "dd": round((l["v"] / peak - 1) * 100, 2),
                     "confirmed": True, "reboundDate": iso(dates[l["reboundI"]]), "reboundClose": l["reboundV"],
                     "reboundPct": round((l["reboundV"] / l["v"] - 1) * 100, 1)})
    if mode == "down":
        legs.append({"n": len(lows) + 1, "date": iso(dates[lo[0]]), "close": lo[1], "dd": round((lo[1] / peak - 1) * 100, 2),
                     "confirmed": False, "reboundDate": None, "reboundClose": None, "reboundPct": None})
    out["lows"] = legs
    out["mode"] = mode
    if mode == "up":
        out["reboundFromLow"] = round((cur / lows[-1]["v"] - 1) * 100, 1)
    # 직전 저점 대비(현재 저점이 진행 중이면 그 앞 저점과 비교)
    if len(legs) >= 2:
        a, b = legs[-2], legs[-1]
        out["vsPrevLow"] = {"prevN": a["n"], "pct": round((b["close"] / a["close"] - 1) * 100, 1)}
    # 신저점 이후 경과(고점 이후 최저 종가 기준)
    li = min(range(pi, n), key=lambda i: vals[i])
    out["lowestClose"] = {"date": iso(dates[li]), "close": vals[li], "tradingDaysSince": n - 1 - li,
                          "newLowToday": li == n - 1}
    ma = lambda k: sum(vals[-k:]) / k
    out["ma"] = {"ma20": round(ma(20), 2), "ma60": round(ma(60), 2), "ma120": round(ma(120), 2)}
    live = dates[-1] == today and _kst_now().hour * 60 + _kst_now().minute < 15 * 60 + 40 and _kst_now().weekday() < 5
    out["liveToday"] = bool(live)
    # 신용
    credit = {}
    b = spreads.get("BAA10Y")
    credit["baa10y"] = _spread_state(b) if b else None
    credit["hy"] = _series_brief(spreads.get("BAMLH0A0HYM2"))
    credit["ig"] = _series_brief(spreads.get("BAMLC0A0CM"))
    out["credit"] = credit
    try:
        out["margin"] = _margin_state(closes, credit_bal, dates[pi])
    except Exception:
        out["margin"] = None
    out["disparity"] = {k: round((cur / out["ma"][k] - 1) * 100, 1) for k in ("ma20", "ma60", "ma120")}
    # 체크리스트. 20일선·2차 저점 항목은 코스피 1990~ 위기일(고점 대비 -25% 이하)로 검증한 규칙이다(HANDOFF 35 참고).
    d_since = out["lowestClose"]["tradingDaysSince"]
    # 2차 저점 지지: 직전 확정 저점(1차)이 있고 아래로 새 저점을 만드는 중일 때, 그 저점이 1차 저점 -3% 이내이고 10거래일 신저점이 없으면 지지
    if mode == "down" and lows:
        l1v, l2v, l2d = lows[-1]["v"], lo[1], n - 1 - lo[0]
        gap = (l2v / l1v - 1) * 100
        if gap >= -3:
            c4 = {"status": "ok" if l2d >= 10 else "no",
                  "text": "진행 중 저점이 직전 저점 대비 %+.1f%% (지지 범위), 신저점 없이 %d거래일 (10 필요)" % (gap, l2d)}
        else:
            c4 = {"status": "no", "text": "진행 중 저점이 직전 저점보다 %.1f%% 낮음 (이탈), 신저점 없이 %d거래일" % (-gap, l2d)}
    elif mode == "down":
        c4 = {"status": "na", "text": "아직 1차 저점이 확정되지 않았습니다 (15% 반등 전)"}
    else:
        c4 = {"status": "na", "text": "저점 확정 뒤 반등 중이라 해당 없음 (다시 내려가 새 저점을 만들면 표시)"}
    cs = credit["baa10y"]
    if cs is None:
        c5 = {"status": "na", "text": "신용 스프레드 데이터를 불러오지 못했습니다"}
    elif cs["episode"] is None:
        c5 = {"status": "na", "text": "확산이 없었으므로 해당 없음 (올해 확산 이력 없음)"}
    elif cs["turned"]:
        c5 = {"status": "ok", "text": "정점 %s 이후 확산분의 %d%% 되돌림" % (cs["episode"]["peakDate"], round(cs["retrace"] * 100))}
    else:
        c5 = {"status": "no", "text": "확산 후 되돌림 %d%% (50%% 필요)" % round((cs["retrace"] or 0) * 100)}
    out["checklist"] = [
        {"key": "noNewLow60", "title": "60거래일 신저점 없음", "status": "ok" if d_since >= 60 else "no",
         "text": "최저 종가 이후 %d거래일 경과 (60 필요)" % d_since, "evidence": "backtest"},
        {"key": "aboveMa60", "title": "종가가 60일선 위", "status": "ok" if cur > out["ma"]["ma60"] else "no",
         "text": "현재 %s / 60일선 %s" % (format(round(cur), ","), format(round(out["ma"]["ma60"]), ",")), "evidence": "backtest"},
        {"key": "ma20Reclaim", "title": "20일선 회복 (신저점 없이 10거래일 + 종가가 20일선 위)",
         "status": "ok" if (d_since >= 10 and cur > out["ma"]["ma20"]) else "no",
         "text": "신저점 없이 %d거래일 (10 필요) / 현재 %s, 20일선 %s" % (d_since, format(round(cur), ","), format(round(out["ma"]["ma20"]), ",")),
         "evidence": "backtest2"},
        {"key": "secondLowHold", "title": "2차 저점 지지 (직전 저점 -3% 이내 + 신저점 없이 10거래일)", **c4, "evidence": "weak"},
        {"key": "creditTurn", "title": "신용 스프레드 정점 이후 꺾임", **c5, "evidence": "weak"},
    ]
    return out


# --- 대시보드 접근 비밀번호 ---
# DASHBOARD_PASSWORD(Render 환경변수)를 설정하면 페이지와 /api/* 전부 로그인이
# 필요해진다. 한 번 로그인하면 쿠키를 30일간 기억해서 휴대폰에서도 매번 칠
# 필요가 없고, /login?key=비밀번호 링크를 북마크해두면 만료/삭제 후에도 한 번
# 탭으로 다시 로그인된다. 환경변수가 비어 있으면 인증을 끈다(설정 전에 배포돼도
# 잠기지 않게). 텔레그램 발송 엔드포인트는 자체 키(TELEGRAM_SUMMARY_KEY)로
# 보호되고, 서버가 자기 자신을 호출하는 내부 요청은 프로세스마다 새로 만든
# INTERNAL_TOKEN 헤더로 통과시킨다.
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
AUTH_COOKIE = "dash_auth"
AUTH_COOKIE_MAX_AGE = 30 * 24 * 3600
KEY_PROTECTED_PREFIXES = (
    "/api/ops/",
    "/api/telegram/send-summary",
    "/api/telegram/check-alert",
    "/api/telegram/announce",
)
INTERNAL_TOKEN = secrets.token_hex(16)
LOGIN_MAX_FAILS = 10
LOGIN_FAIL_WINDOW = 600
_login_fail_times = []
_login_fail_lock = threading.Lock()

LOGIN_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>로그인</title>
<style>
  :root { color-scheme: light dark; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Pretendard,"Apple SD Gothic Neo",sans-serif;
         background:#f4f5f7; color:#14161a; }
  @media (prefers-color-scheme: dark) { body { background:#0b0d10; color:#f2f3f5; } }
  form { width:min(320px, 86vw); display:flex; flex-direction:column; gap:12px; }
  h1 { font-size:18px; margin:0 0 4px; }
  input, button { font-size:16px; padding:12px; border-radius:10px; border:1px solid #8884; background:transparent; color:inherit; }
  button { background:#2563eb; color:#fff; border:0; font-weight:700; }
  .err { color:#dc2626; font-size:13px; min-height:1em; }
</style></head><body>
<form method="post" action="/login">
  <h1>종가베팅 체크리스트</h1>
  <input type="password" name="password" placeholder="비밀번호" autocomplete="current-password" autofocus>
  <div class="err">__ERROR__</div>
  <button type="submit">들어가기</button>
</form></body></html>"""


def _auth_token():
    return hmac.new(DASHBOARD_PASSWORD.encode(), b"dashboard-auth-v1", hashlib.sha256).hexdigest()


def _login_allowed():
    now = time.time()
    with _login_fail_lock:
        _login_fail_times[:] = [t for t in _login_fail_times if now - t < LOGIN_FAIL_WINDOW]
        return len(_login_fail_times) < LOGIN_MAX_FAILS


def _check_password(candidate):
    if not _login_allowed():
        return False
    ok = hmac.compare_digest(candidate.encode(), DASHBOARD_PASSWORD.encode())
    if not ok:
        with _login_fail_lock:
            _login_fail_times.append(time.time())
    return ok


# --- 네이버 업종(약 80개) 공통 ---
# 주도주 "정배열 목록"의 업종별 정배열 비율이 쓴다. (/sector 업종 페이지는 2026-12-14 사용자 요청으로 삭제)
FINE_SKIP_GROUPS = {25}              # '기타'(1,500여 종목 잡다한 묶음)
NAVER_M_INDUSTRY_URL = "https://m.stock.naver.com/api/stocks/industry"


def _naver_get_json(url, retries=2):
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except Exception:
            if attempt == retries:
                raise
            time.sleep(0.5 * (attempt + 1))


# --- 코스피 "20일선 아래 종목 비율" 알림 (장중 09:05~14:55) ---
# 코스피 보통주+우선주(네이버 stockEndType=stock, 약 940종목) 중 현재가가 20일 이동평균 아래인 종목의 비율.
# 20일선 = (어제까지 직전 19일 종가 + 오늘 현재가) / 20. 종목별 일봉은 하루 한 번(08:20 이후) 모아 두고, 장중에는 시세 목록(100종목씩 10번)만 받는다.
# 알림: 85% 이상 → "20 Down 알림 (85% 이상)", 90% 이상 → "20 Down 알림 (90% 이상)", 80% 이하로 내려오면 "20 Down 알림 해제 (80% 이하)" 한 번.
# 상태(level 0/1/2)는 메모리에만 있다. 서버를 장중에 다시 켜면 그때 비율로 조용히 초기화(중복 방지), 장 시간 밖이면 어제 마감 비율로 초기화.
BREADTH_UP1, BREADTH_UP2, BREADTH_DOWN = 85.0, 90.0, 80.0
BREADTH_WINDOW = (9 * 60 + 5, 14 * 60 + 55)      # 알림을 보내는 시간대(분)
BREADTH_INTERVAL = 10 * 60                        # 확인 간격(초). 서버 부담이 크면 30분(1800)으로
BREADTH_CACHE_FROM = 8 * 60 + 20                  # 이 시각 이후 하루 한 번 종목별 일봉을 새로 모은다
_breadth = {"cache": None, "building": False, "level": None, "last_check": 0.0, "last_check_at": None, "boot_in_window": False}
_breadth_lock = threading.Lock()
_breadth_msg_lock = threading.Lock()


def _breadth_page(page):
    d = _naver_get_json(f"https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page={page}&pageSize=100")
    out = []
    for s in d.get("stocks") or []:
        if s.get("stockEndType") != "stock":
            continue
        try:
            price = float(str(s.get("closePrice") or "0").replace(",", ""))
        except ValueError:
            continue
        if price > 0:
            out.append((str(s["itemCode"]), str(s.get("stockName") or ""), price))
    return out, int(d.get("totalCount") or 0)


def _breadth_universe():
    """코스피 종목 목록 + 현재가: [(code, name, price)]. 목록에 ETF 등까지 2,500개(25쪽)라서 쪽을 동시에 받는다
    (Render에서 한 쪽이 약 1초라 순서대로 받으면 27초가 걸렸다)."""
    first, total = _breadth_page(1)
    pages = min(40, (total + 99) // 100)
    out = list(first)
    if pages > 1:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for part, _ in ex.map(_breadth_page, range(2, pages + 1)):
                out.extend(part)
    return out


def _breadth_stock_closes(code, start, end):
    url = f"{NAVER_SISEJSON_URL}?symbol={code}&requestType=1&startTime={start}&endTime={end}&timeframe=day"
    req = urllib.request.Request(url, headers=NAVER_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return [(str(r[0]), float(r[4])) for r in ast.literal_eval(body.strip())[1:]]


def _breadth_build_cache():
    """종목별 최근 종가(오늘 봉은 뺀 어제까지 20개)를 모은다. 약 65초."""
    now = _kst_now()
    today = now.strftime("%Y%m%d")
    start = (now - timedelta(days=60)).strftime("%Y%m%d")
    stocks = {}

    def one(item):
        code, name, _price = item
        try:
            rows = [(d, c) for d, c in _breadth_stock_closes(code, start, today) if d != today]    # 오늘(장중) 봉은 제외
        except Exception:
            return None
        return (code, name, rows) if len(rows) >= 20 else None

    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(one, _breadth_universe()):
            if res:
                code, name, rows = res
                stocks[code] = {"name": name, "closes": [c for _, c in rows[-20:]], "last": rows[-1][0]}
    if len(stocks) < 500:
        raise ValueError(f"종목 일봉을 충분히 모으지 못했습니다({len(stocks)}개)")
    return {"built_for": today, "stocks": stocks}


def _breadth_cache_async():
    with _breadth_lock:
        if _breadth["building"]:
            return
        _breadth["building"] = True

    def work():
        try:
            cache = _breadth_build_cache()
            with _breadth_lock:
                _breadth["cache"] = cache
            print(f"breadth cache built: {len(cache['stocks'])} stocks")
        except Exception as e:
            print(f"breadth cache failed: {e}")
        finally:
            with _breadth_lock:
                _breadth["building"] = False

    threading.Thread(target=work, daemon=True).start()


def breadth_compute():
    """지금 시세로 계산: {"ratio","below","total","prevRatio","kospi":{price,pct}}"""
    with _breadth_lock:
        cache = _breadth["cache"]
    if not cache:
        raise ValueError("종목 일봉을 아직 모으는 중입니다")
    live = _breadth_universe()
    below = total = 0
    for code, _name, price in live:
        s = cache["stocks"].get(code)
        if not s:
            continue
        ma20 = (sum(s["closes"][-19:]) + price) / 20
        total += 1
        if price < ma20:
            below += 1
    pb = pt = 0
    for s in cache["stocks"].values():             # 어제 마감 기준 비율(어제 종가가 어제까지 20일선 아래인 종목)
        c = s["closes"]
        pt += 1
        if c[-1] < sum(c) / 20:
            pb += 1
    if not total:
        raise ValueError("현재가를 받지 못했습니다")
    info = {"ratio": below / total * 100, "below": below, "total": total, "prevRatio": pb / pt * 100 if pt else None}
    try:
        q = _local_get("/api/kospi/quote")
        info["kospi"] = {"price": q["price"], "pct": (q["price"] / q["prevClose"] - 1) * 100 if q.get("prevClose") else None}
    except Exception:
        info["kospi"] = None
    return info


_down20_cache = {"ts": 0.0, "data": None}


_down20_lock = threading.Lock()


def down20_data():
    """종베 페이지용: 현재 20일선 아래 비율(2분 캐시). 이미 누가 계산 중이면 기다리지 않고 지난 값을 준다. (데이터, 에러문구)"""
    now = time.time()
    if _down20_cache["data"] and now - _down20_cache["ts"] < 120:
        return _down20_cache["data"], ""
    if not _down20_lock.acquire(blocking=False):          # 새로고침이 겹쳐도 계산은 한 번만
        if _down20_cache["data"]:
            return _down20_cache["data"], ""
        with _down20_lock:                                 # 첫 계산이면 끝나길 기다렸다가 그 결과를 쓴다
            return (_down20_cache["data"], "") if _down20_cache["data"] else (None, "계산 중")
    try:
        try:
            info = breadth_compute()
        except Exception as e:
            if _down20_cache["data"]:
                return _down20_cache["data"], ""
            return None, str(e)[:120]
        data = {**info, "up1": BREADTH_UP1, "up2": BREADTH_UP2, "down": BREADTH_DOWN,
                "asOf": _kst_now().strftime("%m/%d %H:%M")}
        _down20_cache.update(ts=time.time(), data=data)
        return data, ""
    finally:
        _down20_lock.release()


def breadth_message(kind, info):
    """kind: up1 | up2 | release | test"""
    head = {"up1": f"📉 20 Down 알림 ({BREADTH_UP1:.0f}% 이상)", "up2": f"📉📉 20 Down 알림 ({BREADTH_UP2:.0f}% 이상)",
            "release": f"✅ 20 Down 알림 해제 ({BREADTH_DOWN:.0f}% 이하)",
            "test": "📊 코스피 20일선 아래 종목 비율 (현재)"}[kind]
    lines = [head, f"코스피 20일선 아래 종목 {info['ratio']:.1f}% ({info['below']}/{info['total']}종목)"]
    k = info.get("kospi")
    if k:
        lines.append(f"코스피 {k['price']:,.2f}" + (f" ({k['pct']:+.2f}%)" if k.get("pct") is not None else ""))
    if info.get("prevRatio") is not None:
        lines.append(f"어제 마감 비율 {info['prevRatio']:.1f}%")
    lines.append(f"{_kst_now().strftime('%H:%M')} 기준 · 알림 시간 09:05~14:55")
    return "\n".join(lines)


def run_breadth_check():
    """한 번 확인하고 필요하면 알림. 보낸 메시지 종류(없으면 None)를 돌려준다."""
    info = breadth_compute()
    ratio = info["ratio"]
    with _breadth_msg_lock:
        level = _breadth["level"]
        if level is None:      # 첫 확인: 장중에 켠 서버는 지금 비율로 조용히 초기화, 장 시간 밖에서 켠 서버는 어제 마감 비율로 초기화
            base = ratio if _breadth["boot_in_window"] else (info["prevRatio"] if info["prevRatio"] is not None else ratio)
            level = 2 if base >= BREADTH_UP2 else (1 if base >= BREADTH_UP1 else 0)
            if _breadth["boot_in_window"]:
                _breadth["level"] = level
                return None
        kind = None
        if ratio >= BREADTH_UP2 and level < 2:
            level, kind = 2, "up2"
        elif ratio >= BREADTH_UP1 and level == 0:
            level, kind = 1, "up1"
        elif ratio <= BREADTH_DOWN and level > 0:
            level, kind = 0, "release"
        _breadth["level"] = level
    if kind:
        send_telegram_message(breadth_message(kind, info))
        print(f"breadth alert sent: {kind} {ratio:.1f}%")
    return kind


def _breadth_scheduler():
    boot = _kst_now()
    mins0 = boot.hour * 60 + boot.minute
    _breadth["boot_in_window"] = boot.weekday() < 5 and BREADTH_WINDOW[0] <= mins0 <= BREADTH_WINDOW[1]
    first = True
    while True:
        try:
            now = _kst_now()
            mins = now.hour * 60 + now.minute
            today = now.strftime("%Y%m%d")
            with _breadth_lock:
                cache, building = _breadth["cache"], _breadth["building"]
            if (cache is None or cache["built_for"] != today) and not building and (first or mins >= BREADTH_CACHE_FROM):
                _breadth_cache_async()
            first = False
            in_window = now.weekday() < 5 and BREADTH_WINDOW[0] <= mins <= BREADTH_WINDOW[1]
            if (in_window and cache is not None and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
                    and time.time() - _breadth["last_check"] >= BREADTH_INTERVAL and is_krx_trading_day()):
                _breadth["last_check"] = time.time()
                _breadth["last_check_at"] = now.strftime("%H:%M")
                run_breadth_check()
        except Exception as e:
            print(f"breadth scheduler error: {e}")
        time.sleep(20)


# --- 주봉 4-13-26-52 정배열 종목 목록 (/leader "정배열 목록" 탭) ---
# 보통주만(우선주 제외). 평일 마감 후(ALIGN_SCAN_FROM) 하루 한 번 종목마다 주봉을 받아 정배열 여부·연속 주수를 판정해 메모리에 둔다(화면은 이 결과만 읽음).
# 서버가 재시작되면 메모리가 비므로 부팅 직후 한 번 바로 스캔한다(3~5분, 그동안 화면은 "계산 중").
ALIGN_MARKETS = ["KOSPI", "KOSDAQ"]
ALIGN_SCAN_FROM = 15 * 60 + 50       # 이 시각(KST 분) 이후 하루 한 번 — 16시 시트 스냅샷(snapshot.gs)이 오늘 결과를 쓰도록 16시 전에 끝낸다
_align = {"result": None, "building": False, "progress": None, "error": None}
_align_lock = threading.Lock()


_PREFERRED_NAME = re.compile(r"우[A-Z]?(\(전환\))?$")


def _is_preferred(code, name):
    """우선주: 종목코드 끝자리가 0이 아니고(보통주는 0) 이름이 '…우', '…우B', '…2우B', '…우(전환)'로 끝난다.
    둘 다 봐야 한다 — 이름만 보면 '성우'가, 코드만 보면 '이오플로우' 같은 보통주가 우선주로 잘못 걸린다."""
    return code[-1:] != "0" and bool(_PREFERRED_NAME.search(name))


def _align_page(market, page):
    d = _naver_get_json(f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=100")
    out = []
    for s in d.get("stocks") or []:
        if s.get("stockEndType") != "stock":
            continue
        try:
            price = float(str(s.get("closePrice") or "0").replace(",", ""))
            cap = float(str(s.get("marketValue") or "0").replace(",", ""))   # 억원
        except ValueError:
            continue
        code, name = str(s["itemCode"]), str(s.get("stockName") or "")
        if price > 0 and not _is_preferred(code, name):
            out.append((code, name, price, cap, market))
    return out, int(d.get("totalCount") or 0)


def _align_universe():
    out = []
    for market in ALIGN_MARKETS:
        first, total = _align_page(market, 1)
        out.extend(first)
        pages = min(60, (total + 99) // 100)
        if pages > 1:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for part, _ in ex.map(lambda pg, m=market: _align_page(m, pg), range(2, pages + 1)):
                    out.extend(part)
    return out


ALIGN_SECTOR_TTL = 12 * 3600
ALIGN_SECTOR_MIN = 3          # 업종 통계에 넣는 최소 종목 수(스캔 대상 기준)
_align_sector_cache = {"map": None, "ts": 0.0}


def _align_sector_map():
    """{종목코드: 네이버 세분 업종 이름}. 업종 목록(약 80개)과 각 업종의 구성 종목을 받는다(요청 100여 건, 12시간 캐시).
    '기타'(FINE_SKIP_GROUPS)는 잡다한 묶음이라 뺀다 — 그 종목들은 업종 없음."""
    with _align_lock:
        if _align_sector_cache["map"] is not None and time.time() - _align_sector_cache["ts"] < ALIGN_SECTOR_TTL:
            return _align_sector_cache["map"]
    groups = _naver_get_json(f"{NAVER_M_INDUSTRY_URL}?page=1&pageSize=100").get("groups") or []

    def members(g):
        out, page, total = [], 1, int(g.get("totalCount") or 0)
        while len(out) < total and page <= 20:
            got = _naver_get_json(f"{NAVER_M_INDUSTRY_URL}/{g['no']}?page={page}&pageSize=100").get("stocks") or []
            out.extend(str(x.get("itemCode")) for x in got)
            if len(got) < 100:
                break
            page += 1
        return g.get("name"), out

    mapping = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for name, codes in ex.map(members, [g for g in groups if g.get("no") not in FINE_SKIP_GROUPS]):
            for c in codes:
                mapping.setdefault(c, name)
    if len(mapping) < 500:
        raise ValueError(f"업종 구성 종목을 충분히 받지 못했습니다({len(mapping)}개)")
    with _align_lock:
        _align_sector_cache.update(map=mapping, ts=time.time())
    return mapping


def _align_sectors(items, stocks, mapping):
    """업종별 정배열 통계: 스캔 대상 중 그 업종 종목 수(total)·정배열 수·평균 주수·최근 4주 안에 정배열이 된 신규 수."""
    total = {}
    for code, *_ in stocks:
        sec = mapping.get(code)
        if sec:
            total[sec] = total.get(sec, 0) + 1
    rows = {}
    for it in items:
        sec = mapping.get(it["code"])
        it["sector"] = sec
        if not sec:
            continue
        r = rows.setdefault(sec, {"name": sec, "aligned": 0, "weeksSum": 0, "new": 0, "gains": []})
        r["gains"].append(it["gainSincePct"])
        r["aligned"] += 1
        r["weeksSum"] += it["weeks"]
        r["new"] += 1 if it["weeks"] <= 4 else 0
    out = []
    for sec, n in total.items():
        if n < ALIGN_SECTOR_MIN:
            continue
        r = rows.get(sec, {"name": sec, "aligned": 0, "weeksSum": 0, "new": 0, "gains": []})
        g = sorted(r["gains"])
        med = (g[len(g) // 2] if len(g) % 2 else (g[len(g) // 2 - 1] + g[len(g) // 2]) / 2) if g else None
        out.append({"medianGain": round(med, 1) if med is not None else None,
                    "avgGain": round(sum(g) / len(g), 1) if g else None,
                    "name": sec, "total": n, "aligned": r["aligned"], "ratio": round(r["aligned"] / n * 100, 1),
                    "avgWeeks": round(r["weeksSum"] / r["aligned"], 1) if r["aligned"] else None, "new": r["new"]})
    out.sort(key=lambda r: (r["total"] < 5 or r["aligned"] < 2, -r["ratio"], -r["aligned"]))   # 표본이 작거나 1개뿐인 업종은 아래로
    return out


def _align_run():
    started = _kst_now()
    final = started.weekday() < 5 and started.hour * 60 + started.minute >= ALIGN_SCAN_FROM
    t0 = time.time()
    stocks = _align_universe()
    try:
        mapping = _align_sector_map()
    except Exception as e:
        print(f"align sector map failed: {e}")
        mapping = None
    res = alignscan.scan(stocks, progress=lambda d, t: _align.update(progress=(d, t)))
    if res["failed"] > len(stocks) * 0.2:
        raise ValueError(f"주봉을 받지 못한 종목이 너무 많습니다({res['failed']}/{len(stocks)})")
    res["sectors"] = _align_sectors(res["items"], stocks, mapping) if mapping else None
    res.update(markets=list(ALIGN_MARKETS), builtAt=started.strftime("%Y-%m-%d %H:%M"), finalFor=started.strftime("%Y%m%d") if final else None,
               seconds=round(time.time() - t0))
    return res


def _align_async():
    with _align_lock:
        if _align["building"]:
            return
        _align["building"] = True
        _align["progress"] = (0, 0)

    def work():
        try:
            res = _align_run()
            with _align_lock:
                _align["result"], _align["error"] = res, None
            print(f"align scan done: {len(res['items'])}/{res['total']} aligned, {res['failed']} failed, {res['seconds']}s")
        except Exception as e:
            with _align_lock:
                _align["error"] = str(e)[:200]
            print(f"align scan failed: {e}")
        finally:
            with _align_lock:
                _align["building"] = False

    threading.Thread(target=work, daemon=True).start()


def _align_scheduler():
    # 로컬(사무실 IP 등)에서 서버를 켤 때마다 종목 수천 건을 요청하지 않도록, Render(환경변수 RENDER)에서만 자동으로 돈다.
    # 로컬에서 확인하려면 ALIGN_LOCAL=1로 켠다.
    if not (os.environ.get("RENDER") or os.environ.get("ALIGN_LOCAL")):
        print("align scheduler off (not on Render; set ALIGN_LOCAL=1 to scan locally)")
        return
    time.sleep(20)   # 부팅 직후 다른 초기 수집과 겹치지 않게 조금 늦춘다
    while True:
        try:
            now = _kst_now()
            today = now.strftime("%Y%m%d")
            with _align_lock:
                res, building = _align["result"], _align["building"]
            if not building:
                if res is None or res.get("markets") != ALIGN_MARKETS:
                    _align_async()
                elif now.weekday() < 5 and now.hour * 60 + now.minute >= ALIGN_SCAN_FROM and res.get("finalFor") != today:
                    _align_async()
        except Exception as e:
            print(f"align scheduler error: {e}")
        time.sleep(30)


def align_data():
    with _align_lock:
        res, building, prog, err = _align["result"], _align["building"], _align["progress"], _align["error"]
    if res is None:
        if building:
            d, t = prog or (0, 0)
            return None, "정배열 종목을 모으는 중입니다" + (f" ({d}/{t})" if t else "") + " — 서버를 켠 직후엔 3~5분 걸립니다"
        return None, err or "아직 스캔 전입니다"
    return res, ""


# 종목 일별 수급(최근 7거래일 표)은 "오늘을 뺀 지난 거래일"만 담기 때문에 하루 안에는 값이 변하지 않는다
# (어제 값은 어제 20시 NXT 마감 뒤 확정). 그래서 KST 날짜가 바뀔 때까지 종목별로 메모리에 보관하고,
# 한투 호출(1.3초)은 종목당 하루 한 번만 한다. 한투 성공 응답만 저장(네이버 대체 응답은 저장 안 함).
# 서버가 재시작되면 비워지고 첫 요청 때 다시 채운다(Render 디스크는 재배포 때 지워져 파일 저장은 안 함).
_investors_day_cache = {}   # code -> {"date": "YYYYMMDD(KST)", "data": {...}}
_investors_day_lock = threading.Lock()


def _investors_kis_cached(code, fetch):
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    with _investors_day_lock:
        hit = _investors_day_cache.get(code)
        if hit and hit["date"] == today:
            return hit["data"]
    data = fetch(code)
    if data.get("source") == "kis":
        with _investors_day_lock:
            _investors_day_cache[code] = {"date": today, "data": data}
    return data


# 장 마감 후(15:40~) 종목 "오늘 수급": 장중 가집계(investor-trend-estimate)는 KRX 정규장 기준이라 NXT 체결이 빠지고
# 외국인 부호가 키움(통합 일별)과 반대로 나오기도 한다. 그래서 15:40 이후에는 일별 투자자(통합 UN)의 오늘 행을 쓴다.
# 이 값은 NXT가 끝나는 20:00까지 조금씩 바뀌는 잠정치다. 한투 호출이 1.3초라 30초 캐시 + 오래된 값 먼저 응답(백그라운드 갱신).
INVESTOR_TODAY_FRESH = 30
INVESTOR_TODAY_STALE_OK = 600
_investor_today_cache = {}   # code -> {"ts", "date", "row"}
_investor_today_lock = threading.Lock()
_investor_today_refreshing = set()


def _investor_today_fetch(code):
    data = kis_get("/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily", "FHPTJ04160001",
                   {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": "",
                    "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""})
    rows = data.get("output2") or []
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    row = next((r for r in rows[:2] if r.get("stck_bsop_date") == today), None)
    entry = {"ts": time.time(), "date": today, "row": row}
    with _investor_today_lock:
        _investor_today_cache[code] = entry
        _investor_today_refreshing.discard(code)
    return entry


def investor_today_row(code):
    """오늘 일별 수급 행(없으면 None). 오래된 캐시가 있으면 먼저 돌려주고 뒤에서 갱신한다."""
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    now = time.time()
    with _investor_today_lock:
        hit = _investor_today_cache.get(code)
        if hit and hit["date"] == today:
            age = now - hit["ts"]
            if age < INVESTOR_TODAY_FRESH:
                return hit["row"]
            if age < INVESTOR_TODAY_STALE_OK:
                if code not in _investor_today_refreshing:
                    _investor_today_refreshing.add(code)
                    threading.Thread(target=lambda: _safe(_investor_today_fetch, code), daemon=True).start()
                return hit["row"]
    return _investor_today_fetch(code)["row"]


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:
        with _investor_today_lock:
            _investor_today_refreshing.clear()


class Handler(http.server.SimpleHTTPRequestHandler):
    def _has_valid_cookie(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE and hmac.compare_digest(v.encode(), _auth_token().encode()):
                return True
        return False

    def _authorized(self, path):
        if not DASHBOARD_PASSWORD:
            return True
        if hmac.compare_digest(self.headers.get("X-Internal-Token", "").encode(), INTERNAL_TOKEN.encode()):
            return True
        if path.startswith(KEY_PROTECTED_PREFIXES):
            return True
        return self._has_valid_cookie()

    def _login_redirect(self, set_cookie):
        self.send_response(302)
        self.send_header("Location", "/")
        if set_cookie:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_header(
                "Set-Cookie",
                f"{AUTH_COOKIE}={_auth_token()}; Max-Age={AUTH_COOKIE_MAX_AGE}; Path=/; HttpOnly; SameSite=Lax{secure}",
            )
        self.end_headers()

    def _send_login_page(self, error="", status=200):
        body = LOGIN_PAGE.replace("__ERROR__", error).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def handle_login_get(self):
        if not DASHBOARD_PASSWORD:
            self._login_redirect(False)
            return
        key = self.query_param("key")
        if key:
            if _check_password(key):
                self._login_redirect(True)
            else:
                self._send_login_page("비밀번호가 맞지 않습니다", 401)
            return
        self._send_login_page()

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/login" or not DASHBOARD_PASSWORD:
            self.send_json(404, {"error": "not found"})
            return
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode(errors="replace"))
        if _check_password(form.get("password", [""])[0]):
            self._login_redirect(True)
        elif not _login_allowed():
            self._send_login_page("시도 횟수가 많아 잠시 후 다시 시도해주세요", 429)
        else:
            self._send_login_page("비밀번호가 맞지 않습니다", 401)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/login":
            self.handle_login_get()
            return
        if path == "/healthz":
            # Render가 배포마다 넣어주는 커밋 해시 - 배포가 실제로 반영됐는지
            # 확인하는 용도 (저장소가 public이라 노출돼도 무방).
            self.send_json(200, {"ok": True, "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:7] or None})
            return
        if not self._authorized(path):
            if path.startswith("/api/"):
                self.send_json(401, {"error": "unauthorized"})
            else:
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
            return
        if self.path.startswith("/api/quote"):
            self.handle_quote()
        elif urllib.parse.urlparse(self.path).path == "/api/us2y":
            self.handle_us2y()
        elif urllib.parse.urlparse(self.path).path == "/api/vkospi":
            try:
                daily = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("daily")
                self.send_json(200, {"rows": vkospi_daily()} if daily else vkospi_quote())
            except Exception as e:
                self.send_json(502, {"error": str(e)[:200]})
        elif self.path.startswith("/api/kospi/quote"):
            self.handle_kospi_quote()
        elif self.path.startswith("/api/kospi/history"):
            self.handle_kospi_history()
        elif self.path.startswith("/api/stock/search"):
            self.handle_stock_search()
        elif urllib.parse.urlparse(self.path).path == "/api/ops/valuation":
            self.handle_ops_valuation()
        elif urllib.parse.urlparse(self.path).path == "/api/stock/valuation":
            self.handle_stock_valuation()
        elif self.path.startswith("/api/stock/quote"):
            self.handle_stock_quote()
        elif self.path.startswith("/api/stock/history"):
            self.handle_stock_history()
        elif self.path.startswith("/api/stock/investors"):
            self.handle_stock_investors()
        elif self.path.startswith("/api/stock/theme"):
            self.handle_stock_theme()
        elif self.path.startswith("/api/stock/investor-live"):
            self.handle_stock_investor_live()
        elif self.path.startswith("/api/stock/program-trade"):
            self.handle_stock_program_trade()
        elif self.path.startswith("/api/telegram/send-summary"):
            self.handle_telegram_send_summary()
        elif self.path.startswith("/api/telegram/check-alert"):
            self.handle_check_threshold_alert()
        elif self.path.startswith("/api/telegram/announce"):
            self.handle_telegram_announce()
        elif self.path.startswith("/api/rsi-rule/add"):
            self.handle_rsi_watch_add()
        elif self.path.startswith("/api/rsi-rule/remove"):
            self.handle_rsi_watch_remove()
        elif self.path.startswith("/api/rsi-rule/watch"):
            self.handle_rsi_watch_get()
        elif self.path.startswith("/api/ops/rsi-rule"):
            self.handle_ops_rsi_rule()
        elif self.path.startswith("/api/nbreak/add"):
            self.handle_nb_watch_add()
        elif self.path.startswith("/api/nbreak/remove"):
            self.handle_nb_watch_remove()
        elif self.path.startswith("/api/nbreak/watch"):
            self.handle_nb_watch_get()
        elif self.path.startswith("/api/ops/nbreak"):
            self.handle_ops_nbreak()
        elif self.path.startswith("/api/watchlist/add"):
            self.handle_watchlist_add()
        elif self.path.startswith("/api/watchlist/remove"):
            self.handle_watchlist_remove()
        elif self.path.startswith("/api/watchlist"):
            self.handle_watchlist_get()
        elif self.path.startswith("/api/market/volume-rank-flows"):
            self.handle_volume_rank_flows()
        elif self.path.startswith("/api/market/volume-rank"):
            self.handle_volume_rank()
        elif self.path.startswith("/api/kospi/flow-trend"):
            self.handle_kospi_flow_trend()
        elif self.path.startswith("/api/market/trading-value"):
            self.handle_market_trading_value()
        elif self.path.startswith("/api/market/breadth"):
            self.handle_market_breadth()
        elif self.path.startswith("/api/ops/snapshot"):
            self.handle_ops_snapshot()
        elif urllib.parse.urlparse(self.path).path == "/api/crisis/history":
            self.handle_crisis_history()
        elif urllib.parse.urlparse(self.path).path == "/api/crisis/semis":
            self.handle_crisis_semis()
        elif urllib.parse.urlparse(self.path).path == "/api/record/issues":
            self.handle_record_issues()
        elif urllib.parse.urlparse(self.path).path == "/api/record/cycle":
            self.handle_record_cycle()
        elif urllib.parse.urlparse(self.path).path == "/api/record/rates":
            self.handle_record_rates()
        elif urllib.parse.urlparse(self.path).path == "/api/record/regime":
            self.handle_record_regime()
        elif urllib.parse.urlparse(self.path).path == "/api/us-events":
            self.handle_us_events()
        elif self.path.startswith("/api/crisis"):
            self.handle_crisis()
        elif self.path.startswith("/api/ops/score-snapshot"):
            self.handle_ops_score_snapshot()
        elif self.path.startswith("/api/ops/stock-flow"):
            self.handle_ops_stock_flow()
        elif self.path.startswith("/api/ops/regime"):
            self.handle_ops_regime()
        elif self.path.startswith("/api/ops/timing"):
            self.handle_ops_timing()
        elif self.path.startswith("/api/ops/kis-minute"):
            self.handle_ops_kis_minute()
        elif self.path.startswith("/api/ops/kis-income"):
            self.handle_ops_kis_income()
        elif self.path.startswith("/api/ops/kis-raw"):
            self.handle_ops_kis_raw()
        elif self.path.startswith("/api/ops/dart-check"):
            self.handle_ops_dart_check()
        elif self.path.startswith("/api/ops/fred-check"):
            self.handle_ops_fred_check()
        elif self.path.startswith("/api/ops/us-cal"):
            self.handle_ops_us_cal()
        elif self.path.startswith("/api/market/mdd"):
            try:
                self.send_json(200, mdd_data())
            except Exception as e:
                self.send_json(503, {"error": str(e)[:120]})
        elif self.path.startswith("/api/align"):
            data, err = align_data()
            self.send_json(200 if data else 503, data or {"error": err})
        elif self.path.startswith("/api/market/down20"):
            data, err = down20_data()
            if data is None:
                self.send_json(503, {"error": err})
            else:
                self.send_json(200, data)
        elif self.path.startswith("/api/ops/breadth"):
            self.handle_ops_breadth()
        elif self.path.startswith("/api/leader"):
            self.handle_leader()
        elif urllib.parse.urlparse(self.path).path in ("/leader", "/leader.html"):
            self.path = "/leader.html"
            super().do_GET()
        elif urllib.parse.urlparse(self.path).path in ("/risk", "/risk.html"):
            # 손절 계산기: 보유 수량·평단은 브라우저(localStorage)에만 저장, 서버엔 종목코드만 간다. 로그인 쿠키 필요(위 _authorized).
            self.path = "/risk.html"
            super().do_GET()
        elif urllib.parse.urlparse(self.path).path in ("/crisis", "/crisis.html"):
            # 위기 상황판: 코스피 낙폭 위치·반등 체크리스트·미국 신용 스프레드. 보유 종목은 /risk와 같은 localStorage에서 읽는다.
            self.path = "/crisis.html"
            super().do_GET()
        elif urllib.parse.urlparse(self.path).path in ("/api/rank/history", "/api/ops/rank"):
            # 거래대금 순위 변화(/rank). /api/ops/rank 는 점검용(키, KEY_PROTECTED_PREFIXES 로 로그인 없이 통과 → 여기서 키 확인).
            if self.path.startswith("/api/ops/") and (not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY):
                self.send_json(403, {"error": "forbidden"})
            else:
                try:
                    self.send_json(200, _rank_history())
                except Exception as e:
                    self.send_json(503, {"error": str(e)[:200]})
        elif urllib.parse.urlparse(self.path).path in ("/rank", "/rank.html"):
            # 거래대금 순위 변화: 시트에 쌓인 날짜별 TOP10/20 의 순위 이동·신규 진입·이탈.
            self.path = "/rank.html"
            super().do_GET()
        elif urllib.parse.urlparse(self.path).path in ("/record", "/record.html"):
            # 기록판: 코스피 큰 상승·하락 이슈를 지수 위 화살표로 쌓아 두는 페이지(record_issues.json).
            self.path = "/record.html"
            super().do_GET()
        elif urllib.parse.urlparse(self.path).path in ("/", "/index.html"):
            super().do_GET()
        else:
            # SimpleHTTPRequestHandler would otherwise serve every file in
            # this folder (server.py, HANDOFF.md, .kis_token_cache.json...).
            self.send_json(404, {"error": "not found"})

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def query_param(self, name):
        query = urllib.parse.urlparse(self.path).query
        return urllib.parse.parse_qs(query).get(name, [""])[0]

    def require_stock_code(self):
        code = self.query_param("code").strip().upper()
        if not STOCK_CODE_RE.match(code):
            self.send_json(400, {"error": "invalid or missing code"})
            return None
        return code

    def handle_quote(self):
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        symbol = params.get("symbol", [""])[0]
        if not symbol:
            self.send_json(400, {"error": "missing symbol"})
            return
        range_ = params.get("range", ["1d"])[0]
        interval = params.get("interval", ["2m"])[0]
        if range_ not in ALLOWED_RANGES or interval not in ALLOWED_INTERVALS:
            self.send_json(400, {"error": "invalid range/interval"})
            return

        encoded_symbol = urllib.parse.quote(symbol, safe="")
        last_err = None
        for host in YAHOO_HOSTS:
            url = (
                f"{host}/v8/finance/chart/{encoded_symbol}"
                f"?range={range_}&interval={interval}&includePrePost=false"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = resp.read()
                if symbol.endswith("=F") and range_ == "1d":
                    try:
                        data = json.loads(body)
                        meta = data["chart"]["result"][0]["meta"]
                        prev = futures_prev_close(symbol, meta)
                        if prev:
                            meta["previousClose"] = prev
                            body = json.dumps(data).encode()
                    except Exception as e:  # noqa: BLE001  일봉을 못 받으면 야후 값 그대로
                        print(f"[quote] {symbol} 전일 종가 보정 실패: {e}", flush=True)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = str(e)

        self.send_json(502, {"error": last_err or "upstream unavailable"})

    def handle_us2y(self):
        """미국채 2년물(네이버, 실시간). 기본은 현재 값, ?daily=1 이면 일봉. 표시만 하고 신호등 점수에는 넣지 않는다."""
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            self.send_json(200, {"rows": us2y_daily()} if params.get("daily") else us2y_quote())
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_kospi_quote(self):
        req = urllib.request.Request(NAVER_QUOTE_URL, headers=NAVER_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            d = data["datas"][0]
            price = float(d["closePriceRaw"])
            change = float(d["compareToPreviousClosePriceRaw"])
            epoch = None
            traded_at = d.get("localTradedAt")
            if traded_at:
                try:
                    epoch = int(datetime.fromisoformat(traded_at).timestamp())
                except ValueError:
                    epoch = None
            self.send_json(200, {
                "price": price,
                "prevClose": price - change,
                "open": float(d["openPriceRaw"]),
                "high": float(d["highPriceRaw"]),
                "low": float(d["lowPriceRaw"]),
                "time": epoch,
                "marketStatus": d.get("marketStatus"),
            })
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_kospi_history(self):
        try:
            closes = naver_daily_closes("KOSPI")
            self.send_json(200, {"closes": closes})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_stock_search(self):
        q = self.query_param("q").strip()
        if not q:
            self.send_json(400, {"error": "missing q"})
            return
        url = NAVER_STOCK_SEARCH_URL.format(query=urllib.parse.quote(q))
        req = urllib.request.Request(url, headers=NAVER_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            items = [
                {"code": it["code"], "name": it["name"], "market": it.get("typeName")}
                for it in data.get("items", [])
                if it.get("category") == "stock"
            ]
            self.send_json(200, {"items": items[:10]})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_stock_quote(self):
        code = self.require_stock_code()
        if not code:
            return
        req = urllib.request.Request(NAVER_STOCK_QUOTE_URL.format(code=code), headers=NAVER_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            d = data["datas"][0]
            price = float(d["closePriceRaw"])
            change = float(d["compareToPreviousClosePriceRaw"])
            epoch = None
            traded_at = d.get("localTradedAt")
            if traded_at:
                try:
                    epoch = int(datetime.fromisoformat(traded_at).timestamp())
                except ValueError:
                    epoch = None
            self.send_json(200, {
                "name": d.get("stockName"),
                "price": price,
                "prevClose": price - change,
                "open": float(d["openPriceRaw"]),
                "high": float(d["highPriceRaw"]),
                "low": float(d["lowPriceRaw"]),
                "time": epoch,
                "marketStatus": d.get("marketStatus"),
            })
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_stock_history(self):
        code = self.require_stock_code()
        if not code:
            return
        try:
            closes = naver_daily_closes(code)
            self.send_json(200, {"closes": closes})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_stock_investors(self):
        code = self.require_stock_code()
        if not code:
            return
        if KIS_APP_KEY and KIS_APP_SECRET:
            try:
                self.send_json(200, _investors_kis_cached(code, self._fetch_investors_kis))
                return
            except Exception:
                pass  # fall through to the Naver-based approximation below
        try:
            self.send_json(200, self._fetch_investors_naver(code))
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def _fetch_investors_kis(self, code):
        # Real net-buy amounts for the prior trading day, straight from KRX
        # (via KIS), rather than Naver's share quantity approximated by
        # qty x close price. FID_INPUT_DATE_1 left blank returns the most
        # recently settled business day - during market hours that's
        # yesterday, but after today's own close (~15:40) it becomes today.
        # output2 is a descending list of days, so when the first row turns
        # out to be today, the row right after it is the actual prior day -
        # always use that one, regardless of what time this is called.
        data = kis_get(
            "/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily",
            "FHPTJ04160001",
            {
                # 이 TR은 공식 문서상 "UN"(통합)을 지원한다 - "J"(KRX 단독)로 두면
                # NXT 체결분이 빠져 종목별 수급이 실제(키움 MTS 통합 기준)와
                # 어긋난다(부호까지 반대로 나오는 경우도 확인됨).
                "FID_COND_MRKT_DIV_CODE": "UN",
                "FID_INPUT_ISCD": code,
                "FID_INPUT_DATE_1": "",
                "FID_ORG_ADJ_PRC": "",
                "FID_ETC_CLS_CODE": "",
            },
        )
        rows = data.get("output2") or []
        if not rows:
            raise ValueError("데이터 없음")
        today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
        trading_rows = [r for r in rows if r.get("stck_bsop_date") != today]
        if not trading_rows:
            trading_rows = rows
        row = trading_rows[0]

        def to_entry(r):
            return {
                "date": r.get("stck_bsop_date"),
                "individual": int(r.get("prsn_ntby_tr_pbmn", 0)) * 1_000_000,
                "foreign": int(r.get("frgn_ntby_tr_pbmn", 0)) * 1_000_000,
                "institution": int(r.get("orgn_ntby_tr_pbmn", 0)) * 1_000_000,
            }

        # A single call already returns ~30 days in output2 (descending), so
        # a week's history costs nothing extra - just keep more of what we
        # already fetched.
        entry = to_entry(row)
        entry["individualQty"] = int(row.get("prsn_ntby_qty", 0))
        entry["foreignQty"] = int(row.get("frgn_ntby_qty", 0))
        entry["institutionQty"] = int(row.get("orgn_ntby_qty", 0))
        entry["source"] = "kis"
        entry["history"] = [to_entry(r) for r in trading_rows[:7]]
        return entry

    def _fetch_investors_naver(self, code):
        req = urllib.request.Request(NAVER_STOCK_INVESTOR_URL.format(code=code), headers=NAVER_HEADERS)
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        if not data:
            raise ValueError("no data for code")
        row = data[0]
        close_price = int(row["closePrice"])
        individual_qty = int(row["individualPureBuyQuant"])
        foreign_qty = int(row["foreignerPureBuyQuant"])
        institution_qty = int(row["organPureBuyQuant"])
        # Naver only gives net share quantity per investor type, not won
        # value, so approximate the money amount using that day's close
        # price (same qty x close convention as the old market-wide investor card).
        # This fallback path only ever gets called if the KIS call above
        # failed, and Naver's endpoint only gives one day - no week history.
        return {
            "date": row.get("bizdate"),
            "individual": individual_qty * close_price,
            "foreign": foreign_qty * close_price,
            "institution": institution_qty * close_price,
            "individualQty": individual_qty,
            "foreignQty": foreign_qty,
            "institutionQty": institution_qty,
            "source": "naver",
            "history": [{
                "date": row.get("bizdate"),
                "individual": individual_qty * close_price,
                "foreign": foreign_qty * close_price,
                "institution": institution_qty * close_price,
            }],
        }

    def handle_stock_theme(self):
        code = self.require_stock_code()
        if not code:
            return
        info = STOCK_THEMES.get(code)
        self.send_json(200, {"found": info is not None, "info": info})

    def handle_stock_investor_live(self):
        code = self.require_stock_code()
        if not code:
            return
        if not KIS_APP_KEY or not KIS_APP_SECRET:
            self.send_json(503, {"error": "KIS API 키가 설정되지 않았습니다"})
            return
        now_kst = datetime.now(timezone.utc) + timedelta(hours=9)
        # 평일엔 시간과 상관없이 통합(UN) 일별의 오늘 행을 먼저 쓴다(키움 통합 기준과 같음). 장중 가집계는 KRX 정규장만
        # 집계해 NXT 체결이 빠지고 외국인 부호가 키움과 반대로 나오기도 한다(2026-11-10 하이닉스 장중).
        # 오늘 행이 없거나 값이 전부 0(집계 전 자리표시)이면 예전처럼 가집계로 돌아간다.
        if now_kst.weekday() < 5:
            try:
                row = investor_today_row(code)
            except Exception:
                row = None
            if row and not all(int(row.get(k, 0) or 0) == 0 for k in ("frgn_ntby_qty", "orgn_ntby_qty", "prsn_ntby_qty")):
                self.send_json(200, {
                    "source": "daily",
                    "checkpoint": "daily",
                    "foreignQty": int(row.get("frgn_ntby_qty", 0)),
                    "institutionQty": int(row.get("orgn_ntby_qty", 0)),
                    "sumQty": int(row.get("frgn_ntby_qty", 0)) + int(row.get("orgn_ntby_qty", 0)),
                    "individualQtyEstimated": int(row.get("prsn_ntby_qty", 0)),   # 일별은 개인 실제값이 있다
                    "amountsM": {"individual": row.get("prsn_ntby_tr_pbmn"), "foreign": row.get("frgn_ntby_tr_pbmn"),
                                 "institution": row.get("orgn_ntby_tr_pbmn")},
                })
                return
        try:
            data = kis_get(
                "/uapi/domestic-stock/v1/quotations/investor-trend-estimate",
                "HHPTJ04160200",
                {"MKSC_SHRN_ISCD": code},
            )
            rows = data.get("output2") or []
            if not rows:
                raise ValueError("데이터 없음 (장 시작 전이거나 첫 집계 전일 수 있음)")
            latest = max(rows, key=lambda r: int(r.get("bsop_hour_gb", 0) or 0))
            foreign_qty = int(latest.get("frgn_fake_ntby_qty", 0))
            institution_qty = int(latest.get("orgn_fake_ntby_qty", 0))
            sum_qty = int(latest.get("sum_fake_ntby_qty", 0))
            self.send_json(200, {
                "source": "estimate",
                "checkpoint": latest.get("bsop_hour_gb"),
                "foreignQty": foreign_qty,
                "institutionQty": institution_qty,
                "sumQty": sum_qty,
                # KIS/KRX only estimate 외국인+기관 in real time; 개인 is not
                # separately tracked intraday. Since net buy quantity across
                # all investor types sums to ~0 for a given stock, 개인 is
                # approximated as the mirror image of the foreign+institution
                # total (ignores 기타법인, which is usually small).
                "individualQtyEstimated": -sum_qty,
            })
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_stock_program_trade(self):
        code = self.require_stock_code()
        if not code:
            return
        if not KIS_APP_KEY or not KIS_APP_SECRET:
            self.send_json(503, {"error": "KIS API 키가 설정되지 않았습니다"})
            return
        try:
            data = kis_get(
                "/uapi/domestic-stock/v1/quotations/program-trade-by-stock",
                "FHPPG04650101",
                # "J" (KRX only) can even show the opposite sign from what a
                # user sees in their own MTS app, which defaults to "UN"
                # (통합 = KRX+NXT combined) - match that so the numbers agree.
                {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code},
            )
            rows = data.get("output") or []
            if not rows:
                raise ValueError("데이터 없음")
            latest = rows[0]
            self.send_json(200, {
                "time": latest.get("bsop_hour"),
                "netQty": int(latest.get("whol_smtn_ntby_qty", 0)),
                "netAmount": int(latest.get("whol_smtn_ntby_tr_pbmn", 0)),
            })
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_kospi_flow_trend(self):
        try:
            self.send_json(200, _build_flow_trend())
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_market_trading_value(self):
        try:
            self.send_json(200, _fetch_market_trading_value())
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_market_breadth(self):
        if not KIS_APP_KEY or not KIS_APP_SECRET:
            self.send_json(503, {"error": "KIS API 키가 설정되지 않았습니다"})
            return
        try:
            self.send_json(200, _fetch_market_breadth())
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_volume_rank(self):
        if not KIS_APP_KEY or not KIS_APP_SECRET:
            self.send_json(503, {"error": "KIS API 키가 설정되지 않았습니다"})
            return
        try:
            self.send_json(200, {"rows": _fetch_volume_rank()})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_volume_rank_flows(self):
        if not KIS_APP_KEY or not KIS_APP_SECRET:
            self.send_json(503, {"error": "KIS API 키가 설정되지 않았습니다"})
            return
        try:
            self.send_json(200, _fetch_volume_rank_flows())
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_telegram_send_summary(self):
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            self.send_json(503, {"error": "텔레그램 설정이 안 되어 있습니다"})
            return
        if not is_krx_trading_day():
            self.send_json(200, {"ok": True, "skipped": "market_holiday"})
            return
        # 서버 안 스케줄러(_summary_scheduler)가 이미 이 시각 요약을 보냈으면(GitHub 크론이 늦게 와도)
        # 중복 발송하지 않는다. 수동 테스트는 force=1로 우회(이 경우 시각 기록도 안 남김).
        force = self.query_param("force") == "1"
        if not force:
            now = datetime.now(timezone.utc) + timedelta(hours=9)
            slot, fresh = claim_summary_slot(now, window=150)
            if slot and not fresh:
                self.send_json(200, {"ok": True, "skipped": "already_sent", "slot": slot})
                return
            if not slot:
                # 어느 정시 슬롯에도 속하지 않는 시각의 자동 호출(GitHub 크론이 몇 시간씩 늦게 도는 경우,
                # 2026-10-13 19:40 호출이 23:04에 도착)은 보내지 않는다. 수동 테스트는 force=1.
                self.send_json(200, {"ok": True, "skipped": "outside_schedule"})
                return
        try:
            send_telegram_message(build_dashboard_summary_text())
            self.send_json(200, {"ok": True})
        except Exception as e:
            if not force and slot and fresh:
                release_summary_slot(now, slot)
            self.send_json(502, {"error": str(e)})

    def handle_check_threshold_alert(self):
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            self.send_json(503, {"error": "텔레그램 설정이 안 되어 있습니다"})
            return
        # 정시 요약(09:10~19:40)과 같은 시간대에만 - cron 지연이나 수동 호출로
        # 장 밖 시간에 알림이 나가지 않도록 서버에서도 한 번 더 막는다.
        now = datetime.now(timezone.utc) + timedelta(hours=9)
        if not (9 * 60 <= now.hour * 60 + now.minute <= 20 * 60):
            self.send_json(200, {"sent": False, "skipped": "outside_hours"})
            return
        if not is_krx_trading_day():
            self.send_json(200, {"sent": False, "skipped": "market_holiday"})
            return
        try:
            result = check_threshold_alert()
            result["ma"] = check_ma_proximity_alert()
            self.send_json(200, result)
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_telegram_announce(self):
        # 자동 발송(정시 요약/임계값 알림)과 별개로, 채널에 한 번 보낼 공지
        # 텍스트를 수동으로 보낼 때 쓰는 용도. 같은 키로 보호.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            self.send_json(503, {"error": "텔레그램 설정이 안 되어 있습니다"})
            return
        text = self.query_param("text")
        if not text:
            self.send_json(400, {"error": "missing text"})
            return
        try:
            send_telegram_message(text)
            self.send_json(200, {"ok": True})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_ops_score_snapshot(self):
        # 승률 검증용 점수 기록: 매크로/종목 체크 점수를 한 줄로 돌려준다(저장은 GitHub Actions가
        # data 브랜치 CSV에 붙임 - Render 무료 서버는 파일이 사라지므로 서버에 저장하지 않는다).
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        if not is_krx_trading_day():
            self.send_json(200, {"ok": True, "skipped": "market_holiday"})
            return
        try:
            slot = self.query_param("slot") or ""
            today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d")
            # 서버 스케줄러가 15:10/19:40에 정시 계산해 둔 것이 있으면 그것을 돌려준다
            # (GitHub 크론이 늦게 와도 기록 시각이 어긋나지 않게).
            row = _score_snap.get((today, slot)) or build_score_snapshot(slot)
            self.send_json(200, {"ok": True, "row": row})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_ops_valuation(self):
        # 점검용: 한투 종목추정실적 원본 응답 확인(?code=000660). 화면 API는 로그인이 필요해서 키(TELEGRAM_SUMMARY_KEY)로 보호되는 주소를 따로 둔다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        try:
            self.send_json(200, build_valuation(code, True))
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_stock_valuation(self):
        code = self.require_stock_code()
        if not code:
            return
        try:
            debug = self.query_param("debug") == "1"
            self.send_json(200, build_valuation(code, debug))
        except ValueError as e:
            self.send_json(404, {"error": str(e)})
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_crisis_history(self):
        """과거 코스피 위기(-30% 이하) 곡선·요약. build_crisis_history.py 가 만든 crisis_history.json 을 그대로 준다."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crisis_history.json")
        try:
            with open(path, encoding="utf-8") as f:
                self.send_json(200, json.load(f))
        except (OSError, ValueError):
            self.send_json(503, {"error": "crisis_history.json 을 읽지 못했습니다"})

    def handle_crisis_semis(self):
        """삼성전자·SK하이닉스 사이클(고점→저점→전고점 회복) 표. build_semi_cycles.py 가 만든 semi_cycles.json 을 그대로 준다."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "semi_cycles.json")
        try:
            with open(path, encoding="utf-8") as f:
                self.send_json(200, json.load(f))
        except (OSError, ValueError):
            self.send_json(503, {"error": "semi_cycles.json 을 읽지 못했습니다"})

    def handle_record_rates(self):
        """미국 정책금리(연방기금 목표금리)·10년물·물가(CPI)·나스닥과 코스피: 금리 사이클별 코스피·물가, 10년물 변화 구간별 코스피. FRED 6시리즈(6시간 캐시)."""
        try:
            from concurrent.futures import ThreadPoolExecutor
            closes = _fetch_index_closes("KOSPI", 10500)
            with ThreadPoolExecutor(max_workers=6) as ex:
                futs = [ex.submit(_fetch_fred_series, sid, st) for sid, st in (("DFEDTAR", "1999-01-01"), ("DFEDTARU", "1999-01-01"), ("DGS10", "1999-01-01"), ("CPIAUCSL", "1997-01-01"), ("CPILFESL", "1997-01-01"))]   # 물가는 1999년 전년 동월 대비 계산용으로 1997년부터
                fn = ex.submit(_fetch_fred_series, "NASDAQCOM", "1999-01-01")   # 나스닥 종합(겹쳐 그리기용). 실패해도 나머지는 보여 준다
                tar, taru, y10, cpi, core = [f.result() for f in futs]
                try:
                    ndq = fn.result()
                except Exception:
                    ndq = None
            self.send_json(200, build_rates(closes, tar, taru, y10, cpi, core, ndq))
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_record_regime(self):
        """월별 장세(금융·실적·역금융·역실적): 미국 2년물·연준 목표금리와 한국 수출(FRED)로 판정, 코스피 월말 종가와 장세별 과거 등락 요약."""
        try:
            from concurrent.futures import ThreadPoolExecutor
            closes = _fetch_index_closes("KOSPI", 10500)
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(_fetch_fred_series, sid, st) for sid, st in (("DGS2", "1999-01-01"), ("DFEDTAR", "1999-01-01"), ("DFEDTARU", "1999-01-01"), ("XTEXVA01KRM667S", "1998-01-01"))]
                y2, tar, taru, exports = [f.result() for f in futs]
            out = build_regime_monthly(closes, y2, tar, taru, exports, _kst_now().strftime("%Y-%m"))
            try:   # FOMC 결정·요약·점도표(fomc.json, 손으로 채움). 없어도 장세는 보여 준다
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fomc.json"), encoding="utf-8") as f:
                    out["fomc"] = json.load(f)
            except (OSError, ValueError):
                out["fomc"] = None
            self.send_json(200, out)
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_record_cycle(self):
        """미국 대통령 4년 주기(대선 해·취임 첫해·중간선거 해·대선 전해)별 코스피 연간·월별·선거 전후 수익과 앞으로 3년 달력."""
        try:
            closes = _fetch_index_closes("KOSPI", 10500)
            self.send_json(200, build_us_cycle(closes, _kst_now().year))
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_us_events(self):
        """종베 상단 '미국 일정' 띠. us_events.json(미국 동부시간)을 한국 시간으로 바꿔 어제~앞으로 45일 것만 준다."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "us_events.json")
        try:
            with open(path, encoding="utf-8") as f:
                events = json.load(f).get("events") or []
        except (OSError, ValueError):
            self.send_json(503, {"error": "us_events.json 을 읽지 못했습니다"})
            return
        now = _kst_now().replace(tzinfo=None)
        cal, cal_err = _fetch_us_calendar()
        out = build_us_events(events, now, extra=build_ics_events(cal, now) if cal else None)
        if cal_err:
            out["calError"] = cal_err
        self.send_json(200, out)

    def handle_record_issues(self):
        """기록판(/record)의 코스피 이슈 기록(화살표). record_issues.json 의 이슈에 그날 등락·이후 5/20/60거래일 등락을 붙이고 지수 일봉을 같이 준다."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "record_issues.json")
        try:
            with open(path, encoding="utf-8") as f:
                issues = json.load(f).get("issues") or []
        except (OSError, ValueError):
            self.send_json(503, {"error": "record_issues.json 을 읽지 못했습니다"})
            return
        try:
            today = _kst_now().replace(tzinfo=None)
            first = min([i.get("date", "") for i in issues if i.get("date")] or [today.strftime("%Y-%m-%d")])
            span = (today - datetime.strptime(first, "%Y-%m-%d")).days + 120
            days = min(14000, max(10500, -(-span // 100) * 100))   # 최소 10500일(2000년 이후 중간선거 해 띠가 다 보이게, /api/record/midterm 과 같은 캐시 키), 100일 단위로 올림
            closes = _fetch_index_closes("KOSPI", days)
            self.send_json(200, build_record_issues(issues, closes))
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_crisis(self):
        try:
            closes = _fetch_index_closes("KOSPI", 900)
            def one(sid):
                try:
                    return sid, _fetch_fred_series(sid)
                except Exception:
                    return sid, None
            from concurrent.futures import ThreadPoolExecutor
            def bal():
                try:
                    return _fetch_credit_window()
                except Exception:
                    return None
            with ThreadPoolExecutor(max_workers=4) as ex:
                f_bal = ex.submit(bal)
                spreads = dict(ex.map(one, ("BAA10Y", "BAMLH0A0HYM2", "BAMLC0A0CM")))
                credit_bal = f_bal.result()
            self.send_json(200, build_crisis_status(closes, spreads, _kst_now().strftime("%Y%m%d"), credit_bal))
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_ops_snapshot(self):
        # 일지 시트용 하루 스냅샷(Apps Script가 호출). TELEGRAM_SUMMARY_KEY로 보호.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        try:
            self.send_json(200, market_snapshot())
        except Exception as e:
            self.send_json(502, {"error": str(e)[:200]})

    def handle_ops_timing(self):
        # 점검용: 종베가 새로고침 때 부르는 종목 API들의 서버 응답시간(ms). 각 API를 1회 순차 호출(콜드),
        # 다시 1회(캐시), 마지막으로 브라우저처럼 6개를 동시에 호출한 총 시간을 돌려준다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        names = ["quote", "history", "investors", "theme", "investor-live", "program-trade"]
        # 종목 패널이 그 뒤에 순서대로 부르는 동일 산업군 조회(미국 ETF 시세, 국내 ETF 시세)도 같이 잰다.
        extra = {"us-proxy": "/api/quote?symbol=SOXX&range=1d&interval=2m",
                 "kr-proxy": "/api/stock/quote?code=091160",
                 "kospi-quote": "/api/kospi/quote", "kospi-history": "/api/kospi/history",
                 "flow-trend": "/api/kospi/flow-trend", "trading-value": "/api/market/trading-value",
                 "breadth": "/api/market/breadth", "volume-rank": "/api/market/volume-rank",
                 "down20": "/api/market/down20", "mdd": "/api/market/mdd"}
        out = {"code": code, "cold_ms": {}, "warm_ms": {}}

        def timed(n):
            t = time.time()
            try:
                _local_get(extra[n] if n in extra else f"/api/stock/{n}?code={code}")
                err = None
            except Exception as e:
                err = str(e)[:80]
            return round((time.time() - t) * 1000), err

        for n in names + list(extra):
            ms, err = timed(n)
            out["cold_ms"][n] = ms if not err else f"{ms} ERR {err}"
        for n in names + list(extra):
            ms, err = timed(n)
            out["warm_ms"][n] = ms if not err else f"{ms} ERR {err}"
        t0 = time.time()
        threads = [threading.Thread(target=timed, args=(n,)) for n in names]
        [t.start() for t in threads]
        [t.join() for t in threads]
        out["parallel_total_ms"] = round((time.time() - t0) * 1000)
        try:
            out["investor_live"] = _local_get(f"/api/stock/investor-live?code={code}")
        except Exception as e:
            out["investor_live"] = {"error": str(e)[:100]}
        self.send_json(200, out)

    def handle_ops_stock_flow(self):
        # 점검용: 종목 수급을 한투 원본 값으로 그대로 보여준다(키움 화면과 대조할 때 쓴다).
        # daily = 종목별 일별 투자자(통합, 백만원 단위 원본 포함), estimate = 장중 가집계(수량), program = 프로그램매매.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        out = {"code": code}
        try:
            data = kis_get("/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily", "FHPTJ04160001",
                           {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": "",
                            "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""})
            rows = (data.get("output2") or [])[:6]
            out["daily"] = [{"date": r.get("stck_bsop_date"), "close": r.get("stck_clpr"),
                             "indiv_amt_m": r.get("prsn_ntby_tr_pbmn"), "foreign_amt_m": r.get("frgn_ntby_tr_pbmn"),
                             "inst_amt_m": r.get("orgn_ntby_tr_pbmn"), "indiv_qty": r.get("prsn_ntby_qty"),
                             "foreign_qty": r.get("frgn_ntby_qty"), "inst_qty": r.get("orgn_ntby_qty")} for r in rows]
        except Exception as e:
            out["daily"] = {"error": str(e)}
        try:
            data = kis_get("/uapi/domestic-stock/v1/quotations/investor-trend-estimate", "HHPTJ04160200",
                           {"MKSC_SHRN_ISCD": code})
            out["estimate"] = [{"hour": r.get("bsop_hour_gb"), "foreign_qty": r.get("frgn_fake_ntby_qty"),
                                "inst_qty": r.get("orgn_fake_ntby_qty"), "sum_qty": r.get("sum_fake_ntby_qty")}
                               for r in (data.get("output2") or [])]
        except Exception as e:
            out["estimate"] = {"error": str(e)}
        try:
            data = kis_get("/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                           {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code})
            out["price"] = data["output"].get("stck_prpr")
        except Exception as e:
            out["price"] = {"error": str(e)}
        try:
            data = kis_get("/uapi/domestic-stock/v1/quotations/program-trade-by-stock", "FHPPG04650101",
                           {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code})
            r = (data.get("output") or [{}])[0]
            out["program"] = {"time": r.get("bsop_hour"), "net_qty": r.get("whol_smtn_ntby_qty"), "net_amt": r.get("whol_smtn_ntby_tr_pbmn")}
        except Exception as e:
            out["program"] = {"error": str(e)}
        self.send_json(200, out)

    def handle_ops_breadth(self):
        # 점검용: 코스피 "20일선 아래 종목 비율"을 지금 계산해서 보여 준다(상태는 바꾸지 않음). send=1이면 [테스트]로 텔레그램 발송.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        try:
            info = breadth_compute()
            text = breadth_message("test", info)
            sent = False
            if self.query_param("send") == "1":
                send_telegram_message("[테스트] " + text)
                sent = True
            with _breadth_lock:
                state = {"level": _breadth["level"], "cacheDate": (_breadth["cache"] or {}).get("built_for"),
                         "universe": len((_breadth["cache"] or {}).get("stocks", {})), "lastCheck": _breadth["last_check_at"]}
            self.send_json(200, {"info": info, "state": state, "text": text, "sent": sent})
        except Exception as e:
            self.send_json(502, {"error": str(e)[:300]})

    def handle_ops_regime(self):
        # 점검/테스트용: kind=morning|pre|change 메시지를 만들어 보여준다. send=1이면 텔레그램으로도 보낸다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        kind = self.query_param("kind") or "morning"
        if kind not in ("morning", "pre", "change"):
            self.send_json(400, {"error": "kind=morning|pre|change"})
            return
        try:
            if kind == "change":     # 전환이 없어도 형식 확인용으로 예시 메시지를 만든다
                info = compute_regime(include_today=True)
                if not info["changed"]:
                    info = {**info, "changed": True, "prev": "side" if info["regime"] != "side" else "up"}
                    text = build_regime_message("change", info) + "\n(형식 확인용 예시: 실제 전환이 아닙니다)"
                else:
                    text = build_regime_message("change", info)
            else:
                text = regime_message_for(kind)
            info = compute_regime(include_today=False)
            sent = False
            if self.query_param("send") == "1" and text:
                send_telegram_message("[테스트] " + text)
                sent = True
            self.send_json(200, {"text": text, "regime": info, "sent": sent})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_ops_kis_minute(self):
        # 운영/분석용: 한투 주식일별분봉조회(FHKST03010230)로 하루치 1분봉을 모아 돌려준다.
        # 한 번에 120개씩만 주므로 마감(15:30)부터 거꾸로 이어서 받는다. TELEGRAM_SUMMARY_KEY로 보호.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        date = self.query_param("date")
        if not code or not re.fullmatch(r"\d{8}", date or ""):
            if code:
                self.send_json(400, {"error": "date=YYYYMMDD 필요"})
            return
        try:
            mkt = (self.query_param("mkt") or "J").upper()
            self.send_json(200, {"code": code, "date": date, "mkt": mkt, "bars": _fetch_day_minutes(code, date, mkt)})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_ops_us_cal(self):
        # 점검용(키 보호): 구글 캘린더 ICS를 캐시 없이 다시 받아 읽힌 일정 수·실패 사유를 본다. 주소는 내보내지 않는다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        with _us_cal_lock:
            _us_cal_cache["t"] = 0.0
        text, err = _fetch_us_calendar()
        now = _kst_now().replace(tzinfo=None)
        evs = build_ics_events(text, now) if text else []
        self.send_json(200, {"envSet": bool(os.environ.get("US_CAL_ICS_URL")), "error": err,
                             "vevents": text.count("BEGIN:VEVENT") if text else 0, "in45d": len(evs),
                             "events": [{"kst": e["kst"].strftime("%Y-%m-%dT%H:%M"), "title": e["title"],
                                         "allday": e["allday"]} for e in evs[:60]]})

    def handle_ops_fred_check(self):
        # 점검용: Render에서 FRED 시리즈를 캐시 없이 하나씩 받아 시간·상태를 본다(키 보호). ids=쉼표 구분, start=YYYY-MM-DD
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        ids = (self.query_param("ids") or "DGS2").split(",")[:8]
        start = self.query_param("start") or "1999-01-01"
        out = {"cache": {k: {"age": round(time.time() - v[0]), "rows": len(v[1])} for k, v in list(_fred_cache.items())},
               "fail": {k: round(time.time() - v) for k, v in list(_fred_fail.items())}, "tries": []}
        for sid in ids:
            t = time.time()
            try:
                req = urllib.request.Request(FRED_CSV_URL % (sid.strip(), start))
                with urllib.request.urlopen(req, timeout=20) as resp:
                    body = resp.read()
                out["tries"].append({"id": sid, "sec": round(time.time() - t, 2), "bytes": len(body), "head": body[:60].decode("utf-8", "replace")})
            except Exception as e:
                out["tries"].append({"id": sid, "sec": round(time.time() - t, 2), "error": str(e)[:200]})
        self.send_json(200, out)

    def handle_ops_dart_check(self):
        # 점검용: Render에서 OpenDART 접속·응답 시간 확인(키 보호). 키 값은 돌려주지 않는다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        out = {"hasKey": bool(leader.dart_key())}
        t = time.time()
        try:
            d = leader._dart_get("company.json", {"corp_code": "00126380"})
            out["company"] = {"status": d.get("status"), "message": d.get("message"), "sec": round(time.time() - t, 2)}
        except Exception as e:
            out["company"] = {"error": str(e)[:200], "sec": round(time.time() - t, 2)}
        if self.query_param("corp") == "1":
            t = time.time()
            try:
                out["corp"] = {"code": leader._dart_corp_code("005930"), "sec": round(time.time() - t, 2)}
            except Exception as e:
                out["corp"] = {"error": str(e)[:200], "sec": round(time.time() - t, 2)}
        if self.query_param("hist"):
            t = time.time()
            try:
                q, a = leader._fetch_dart_history(self.query_param("hist"))
                out["hist"] = {"quarters": len(q), "annual": len(a), "from": q[0]["period"] if q else None, "sec": round(time.time() - t, 2)}
            except Exception as e:
                out["hist"] = {"error": str(e)[:200], "sec": round(time.time() - t, 2)}
        self.send_json(200, out)

    def handle_ops_kis_raw(self):
        # 운영/탐색용: 한투 시세 조회 API(읽기 전용 GET)를 그대로 호출해 원본 응답 앞부분을 돌려준다.
        # 예) /api/ops/kis-raw?key=..&path=/uapi/domestic-stock/v1/quotations/inquire-index-daily-price&tr=FHPUP02120000&p.FID_INPUT_ISCD=0013...
        # path는 quotations·finance 아래만 허용(finance는 2026-12-14 재무 API 오류 점검용으로 추가). TELEGRAM_SUMMARY_KEY로 보호.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        path, tr = self.query_param("path"), self.query_param("tr")
        if not path.startswith(("/uapi/domestic-stock/v1/quotations/", "/uapi/domestic-stock/v1/finance/")) or not re.fullmatch(r"[A-Za-z0-9]{6,20}", tr or ""):
            self.send_json(400, {"error": "path(quotations·finance 아래)와 tr 필요"})
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        params = {k[2:]: v[0] for k, v in q.items() if k.startswith("p.")}
        limit = int(self.query_param("limit") or 5)
        try:
            data = kis_get(path, tr, params)
            out = {"rt_cd": data.get("rt_cd"), "msg1": data.get("msg1")}
            for k, v in data.items():
                if isinstance(v, list):
                    out[k] = {"count": len(v), "first": v[:limit], "last": v[-1:] if len(v) > limit else []}
                elif k not in out:
                    out[k] = v
            self.send_json(200, out)
        except Exception as e:
            self.send_json(502, {"error": str(e)[:300]})

    def handle_ops_kis_income(self):
        # 운영 확인용: 한투 손익계산서 원본 응답. TELEGRAM_SUMMARY_KEY로 보호.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        try:
            self.send_json(200, leader.kis_income_raw(code, kis_get, self.query_param("div") or "1"))
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_leader(self):
        code = self.require_stock_code()
        if not code:
            return
        try:
            self.send_json(200, leader.analyze(code, kis_get if KIS_APP_KEY and KIS_APP_SECRET else None))
        except leader.NoFinance as e:
            self.send_json(404, {"error": str(e)})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_rsi_watch_get(self):
        items = []
        for code in get_rsi_watch_codes():
            try:
                name = _local_get(f"/api/stock/quote?code={code}").get("name") or code
            except Exception:
                name = code
            items.append({"code": code, "name": name, "status": rsi_rule_status(code)})
        self.send_json(200, {"items": items})

    def handle_rsi_watch_add(self):
        code = self.require_stock_code()
        if code:
            self.send_json(200, {"ok": True, "codes": add_rsi_watch_code(code)})

    def handle_rsi_watch_remove(self):
        code = self.require_stock_code()
        if code:
            self.send_json(200, {"ok": True, "codes": remove_rsi_watch_code(code)})

    def handle_ops_rsi_rule(self):
        # 점검/재현용: 특정 봉(asof=YYYYMMDD&slot=A~F)에서 규칙이 뭘 알렸을지 계산한다.
        # send=1이면 텔레그램으로도 보내며, 과거 재현(asof 지정)은 [테스트] 표시를 붙인다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        try:
            now = datetime.now(timezone.utc) + timedelta(hours=9)
            asof = self.query_param("asof") or now.strftime("%Y%m%d")
            slot = (self.query_param("slot") or "").upper()
            if slot not in ("A", "B", "C", "D", "E", "F"):
                done = _last_completed_slot(now) if asof == now.strftime("%Y%m%d") else "F"
                slot = done or "F"
            ndays = int(self.query_param("ndays") or RSI_HISTORY_DAYS)
            events, cur, name = rsi_rule_evaluate(code, asof, slot, ndays)
            tag = " [테스트·과거 재현]" if self.query_param("asof") else ""
            text = rsirule.format_message(name, cur, events, tag) if cur else ""
            sent = False
            if self.query_param("send") == "1" and text:
                send_telegram_message(text)
                sent = True
            self.send_json(200, {"cur": cur, "events": events, "text": text, "sent": sent})
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_nb_watch_get(self):
        items = []
        for code in get_nb_watch_codes():
            try:
                name = _local_get(f"/api/stock/quote?code={code}").get("name") or code
            except Exception:
                name = code
            st = _nb_status.get(code)
            items.append({"code": code, "name": name, "status": st[1] if st else None})
        self.send_json(200, {"items": items})

    def handle_nb_watch_add(self):
        code = self.require_stock_code()
        if code:
            self.send_json(200, {"ok": True, "codes": add_nb_watch_code(code)})

    def handle_nb_watch_remove(self):
        code = self.require_stock_code()
        if code:
            self.send_json(200, {"ok": True, "codes": remove_nb_watch_code(code)})

    def handle_ops_nbreak(self):
        # 점검용: 특정 날짜(asof=YYYYMMDD) 판정. 텔레 발송은 하지 않는다.
        if not TELEGRAM_SUMMARY_KEY or self.query_param("key") != TELEGRAM_SUMMARY_KEY:
            self.send_json(403, {"error": "forbidden"})
            return
        code = self.require_stock_code()
        if not code:
            return
        try:
            asof = self.query_param("asof") or _kst_now().strftime("%Y%m%d")
            self.send_json(200, nb_evaluate(code, asof))
        except Exception as e:
            self.send_json(502, {"error": str(e)})

    def handle_watchlist_get(self):
        items = []
        for code in get_ma_watch_codes():
            try:
                q = _local_get(f"/api/stock/quote?code={code}")
                items.append({"code": code, "name": q.get("name") or code})
            except Exception:
                items.append({"code": code, "name": code})
        self.send_json(200, {"items": items})

    def handle_watchlist_add(self):
        code = self.require_stock_code()
        if not code:
            return
        self.send_json(200, {"ok": True, "codes": add_ma_watch_code(code)})

    def handle_watchlist_remove(self):
        code = self.require_stock_code()
        if not code:
            return
        self.send_json(200, {"ok": True, "codes": remove_ma_watch_code(code)})

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt, *args):
        pass


# --- Telegram summary broadcast ---
# Lets a scheduled job (GitHub Actions cron) pull a text summary of what the
# dashboard currently shows and post it to a Telegram channel, so checking
# in doesn't require opening the page. Reuses the exact same JSON endpoints
# the frontend calls (via localhost) rather than re-scraping anything, so
# there's exactly one place each data source is fetched from.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_SUMMARY_KEY = os.environ.get("TELEGRAM_SUMMARY_KEY", "")
TELEGRAM_SUMMARY_STOCK_CODE = os.environ.get("TELEGRAM_SUMMARY_STOCK_CODE", "000660")

SIGNAL_EMOJI = {"green": "🟢", "yellow": "🟡", "orange": "🟠", "red": "🔴", None: "⚪"}

# 매크로/종목 체크 % 에 따라 🔥 개수와 강조 문구를 정하는 단계.
# - 한쪽만 기준을 넘으면: 그 줄만 80%+ 🔥1개, 100% 🔥3개.
# - 둘 다 80%+: 양쪽 다 🔥3개 + "불장!!" 문구.
# - 둘 다 100%: 양쪽 다 🔥5개 + "종가베팅 순간이 왔습니다" 문구.
# 매 체크포인트마다 다시 떨어졌다 올랐다 할 수 있는 값이라 그 이상의 강조
# (굵게/채널 고정 등)는 하지 않는다.
ALERT_THRESHOLD = 80


def _fire_tier(macro_pct, stock_pct):
    both = stock_pct is not None

    def solo(pct):
        if pct is None:
            return 0
        if pct >= 100:
            return 3
        if pct >= ALERT_THRESHOLD:
            return 1
        return 0

    if both and macro_pct >= 100 and stock_pct >= 100:
        return 5, 5, "종가베팅 순간이 왔습니다"
    if both and macro_pct >= ALERT_THRESHOLD and stock_pct >= ALERT_THRESHOLD:
        return 3, 3, "불장!!"
    return solo(macro_pct), solo(stock_pct), None


# --- 실시간 임계값 돌파 알림 (정시 발송과 별개) ---
# 매크로/종목 체크 %가 80% 이상이거나 20% 이하일 때 즉시 텔레그램으로 알린다.
# 각각(매크로, 종목) 방향별(80%↑, 20%↓)로 하루(KST)에 한 번만 보낸다 - 값이
# 내려갔다 다시 올라와도 같은 날엔 재알림하지 않는다 (예전엔 히스테리시스로
# 다시 알렸는데 너무 자주 와서 하루 한 번으로 바꿈). 날짜 기록은 프로세스
# 메모리에만 있어서 재배포되면 초기화됨 (개인용 도구라 감수).
ALERT_LOW_THRESHOLD = 20

_alert_day = {
    "macro": {"high": None, "low": None},
    "stock": {"high": None, "low": None},
}
_alert_state_lock = threading.Lock()


def _update_alert_state(key, pct):
    events = []
    if pct is None:
        return events
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    with _alert_state_lock:
        sent = _alert_day[key]
        if pct >= ALERT_THRESHOLD and sent["high"] != today:
            sent["high"] = today
            events.append("high_cross")
        if pct <= ALERT_LOW_THRESHOLD and sent["low"] != today:
            sent["low"] = today
            events.append("low_cross")
    return events


def _kst_now():
    return datetime.now(timezone.utc) + timedelta(hours=9)


def _us_eastern_to_kst(d, hm):
    """미국 동부시간 'YYYY-MM-DD','HH:MM' -> 한국 시간 naive datetime. 서머타임(3월 둘째 일요일 ~ 11월 첫째 일요일)은 UTC-4, 아니면 UTC-5.
    (zoneinfo 는 서버에 tz 데이터가 없을 수 있어 직접 계산한다. 발표가 새벽 2시 전환 시각에 걸리는 일은 없다.)"""
    local = datetime.strptime(d + " " + hm, "%Y-%m-%d %H:%M")
    y = local.year
    mar1 = datetime(y, 3, 1)
    dst_start = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7)
    nov1 = datetime(y, 11, 1)
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
    off = 4 if dst_start <= local < dst_end else 5
    return local + timedelta(hours=off + 9)


US_CAL_ICS_URL = os.environ.get("US_CAL_ICS_URL") or \
    "https://calendar.google.com/calendar/ical/ssgoghgd8j3dtacaru1h2eic18%40group.calendar.google.com/public/basic.ics"
_us_cal_cache = {"t": 0.0, "text": None, "err": None}
_us_cal_lock = threading.Lock()


def _fetch_us_calendar():
    """사용자 구글 캘린더(미국 일정) ICS. 30분 캐시, 실패하면 5분 뒤 재시도하고 그동안은 마지막 성공본을 쓴다."""
    with _us_cal_lock:
        c = _us_cal_cache
        age = time.time() - c["t"]
        if age < (1800 if c["err"] is None else 300):
            return c["text"], c["err"]
        try:
            req = urllib.request.Request(US_CAL_ICS_URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read().decode("utf-8", "replace")
            if "BEGIN:VCALENDAR" not in body:
                raise ValueError("캘린더 형식이 아님(공개 설정 확인)")
            c.update(t=time.time(), text=body, err=None)
        except Exception as e:  # noqa: BLE001 - 캘린더 실패가 띠 전체를 막으면 안 된다
            msg = "HTTP %s" % e.code if isinstance(e, urllib.error.HTTPError) else str(e)[:120]
            c.update(t=time.time(), err="캘린더 조회 실패: " + msg)
        return c["text"], c["err"]


_ICS_DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _ics_unescape(v):
    return v.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()


def _ics_dt(params, value):
    """DTSTART 값 -> (KST naive datetime, 종일 여부). 모르는 시간대면 None."""
    value = value.strip()
    if params.get("VALUE") == "DATE" or (len(value) == 8 and value.isdigit()):
        return datetime.strptime(value[:8], "%Y%m%d"), True
    if value.endswith("Z"):
        return datetime.strptime(value[:15], "%Y%m%dT%H%M%S") + timedelta(hours=9), False
    local = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    tz = params.get("TZID", "")
    if tz in ("Asia/Seoul", ""):
        return local, False
    if tz == "America/New_York":
        return _us_eastern_to_kst(local.strftime("%Y-%m-%d"), local.strftime("%H:%M")), False
    try:
        from zoneinfo import ZoneInfo
        aware = local.replace(tzinfo=ZoneInfo(tz))
        return aware.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None), False
    except Exception:  # noqa: BLE001
        return None


def _ics_expand(start, rrule, lo, hi):
    """간단한 RRULE(DAILY/WEEKLY/MONTHLY/YEARLY, INTERVAL, COUNT, UNTIL, 주간 BYDAY)를 lo~hi 안에서 펼친다."""
    if not rrule:
        return [start]
    r = dict(kv.split("=", 1) for kv in rrule.split(";") if "=" in kv)
    freq, step = r.get("FREQ"), int(r.get("INTERVAL") or 1)
    count = int(r["COUNT"]) if r.get("COUNT") else None
    until = None
    if r.get("UNTIL"):
        u = r["UNTIL"]
        until = datetime.strptime(u[:8], "%Y%m%d") + timedelta(days=1)
    byday = [_ICS_DAYS.index(d[-2:]) for d in r.get("BYDAY", "").split(",") if d[-2:] in _ICS_DAYS]
    out, n, i = [], 0, 0
    while i < 2000:
        if freq == "DAILY":
            cands = [start + timedelta(days=i * step)]
        elif freq == "WEEKLY":
            wk = start - timedelta(days=start.weekday()) + timedelta(weeks=i * step)
            days = sorted(byday) if byday else [start.weekday()]
            cands = [wk + timedelta(days=d) for d in days]
        elif freq == "MONTHLY":
            m = start.month - 1 + i * step
            try:
                cands = [start.replace(year=start.year + m // 12, month=m % 12 + 1)]
            except ValueError:
                cands = []
        elif freq == "YEARLY":
            try:
                cands = [start.replace(year=start.year + i * step)]
            except ValueError:
                cands = []
        else:
            return [start]
        i += 1
        for c in cands:
            if c < start:
                continue
            if (until and c >= until) or (count is not None and n >= count) or c > hi:
                return out
            n += 1
            if c >= lo:
                out.append(c)
    return out


def build_ics_events(text, now_kst):
    """ICS 텍스트 -> build_us_events 의 extra 형식(KST). 반복 일정은 펼치고, 취소·EXDATE·개별 수정(RECURRENCE-ID)을 반영한다."""
    lo = now_kst.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    hi = now_kst + timedelta(days=45)
    lines = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    evs, cur = [], None
    for ln in lines:
        if ln == "BEGIN:VEVENT":
            cur = {"exdates": set()}
        elif ln == "END:VEVENT" and cur is not None:
            evs.append(cur)
            cur = None
        elif cur is not None and ":" in ln:
            head, val = ln.split(":", 1)
            name, *ps = head.split(";")
            params = dict(p.split("=", 1) for p in ps if "=" in p)
            if name == "SUMMARY":
                cur["title"] = _ics_unescape(val)
            elif name in ("DTSTART", "RECURRENCE-ID"):
                cur[name] = _ics_dt(params, val)
            elif name == "RRULE":
                cur["rrule"] = val
            elif name == "UID":
                cur["uid"] = val
            elif name == "STATUS":
                cur["status"] = val.strip()
            elif name == "EXDATE":
                for v in val.split(","):
                    d = _ics_dt(params, v)
                    if d:
                        cur["exdates"].add(d[0])
    moved = {}  # (uid, 원래 시각) -> 개별 수정본이 있으면 원래 반복분은 뺀다
    for e in evs:
        if e.get("RECURRENCE-ID"):
            moved[(e.get("uid"), e["RECURRENCE-ID"][0])] = True
    out = []
    for e in evs:
        st = e.get("DTSTART")
        if not st or e.get("status") == "CANCELLED" or not e.get("title"):
            continue
        start, allday = st
        for k in _ics_expand(start, None if e.get("RECURRENCE-ID") else e.get("rrule"), lo, hi):
            if k in e["exdates"] or (not e.get("RECURRENCE-ID") and (e.get("uid"), k) in moved):
                continue
            # 종일 일정은 그날 미국 장 시작(한국 22:30 무렵)에 둔다
            kk = k.replace(hour=22, minute=30) if allday else k
            if lo <= kk <= hi:
                out.append({"kst": kk, "title": e["title"], "allday": allday})
    return out


_US_TYPE_WORDS = [("FOMC", ("FOMC", "연준 금리", "금리 결정")), ("CPI", ("CPI", "소비자물가")),
                  ("PCE", ("PCE",)), ("고용", ("고용", "NFP", "비농업", "실업률"))]


def _us_type_of(title):
    t = title.upper()
    for typ, words in _US_TYPE_WORDS:
        if any(w.upper() in t for w in words):
            return typ
    return ""


def build_us_events(events, now_kst, extra=None):
    """us_events.json -> 어제 0시(KST) 이후 ~ 45일 안의 일정, 한국 시간 순. 화면이 '오늘 밤'(장 마감 뒤 ~ 다음 날 09시) 여부를 판단한다."""
    lo = now_kst.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    hi = now_kst + timedelta(days=45)
    out = []
    for e in events:
        try:
            k = _us_eastern_to_kst(e["date"], e.get("time") or "08:30")
        except (KeyError, ValueError):
            continue
        if lo <= k <= hi:
            out.append({"kst": k.strftime("%Y-%m-%dT%H:%M"), "type": e.get("type") or "",
                        "title": e.get("title") or "", "imp": int(e.get("imp") or 1),
                        "et": "%s %s ET" % (e["date"], e.get("time") or "08:30"), "src": "json"})
    # 캘린더 일정을 합친다. us_events.json 과 같은 날 같은 종류(FOMC·CPI·PCE·고용)면 중복으로 보고 뺀다.
    seen = {(x["kst"][:10], x["type"]) for x in out}
    for e in extra or []:
        typ = _us_type_of(e["title"])
        key = e["kst"].strftime("%Y-%m-%d")
        if typ and (key, typ) in seen:
            continue
        seen.add((key, typ or e["title"]))
        out.append({"kst": e["kst"].strftime("%Y-%m-%dT%H:%M"), "type": typ, "title": e["title"],
                    "imp": 2 if typ in ("FOMC", "CPI") else 1, "allday": e["allday"],
                    "et": "구글 캘린더" + (" (종일)" if e["allday"] else ""), "src": "cal"})
    out.sort(key=lambda x: x["kst"])
    return {"now": now_kst.strftime("%Y-%m-%dT%H:%M"), "events": out}


def _boot_silent_day(start_min, end_min):
    """서버가 [start_min, end_min](KST 분) 구간 중에 켜졌으면 오늘 날짜를, 아니면 None.
    재시작 직후에는 메모리의 '이미 보냈다/발동했다' 기록이 비어 있어, 그냥 평가하면 방금 전에 보낸 알림이
    다시 나간다(2026-10-13 배포 때 5일선 근접 알림과 정시 요약이 또 나옴). 이 날짜에 한해 첫 평가는
    상태만 갱신하고 발송하지 않는다."""
    now = _kst_now()
    mins = now.hour * 60 + now.minute
    return now.strftime("%Y%m%d") if now.weekday() < 5 and start_min <= mins <= end_min else None


_boot_silent = {"threshold": _boot_silent_day(9 * 60, 15 * 60 + 30), "ma": _boot_silent_day(9 * 60, 20 * 60)}


def _consume_boot_silent(key):
    """오늘 부팅 후 첫 평가면 True(한 번만)."""
    with _alert_state_lock:
        if _boot_silent.get(key) == _kst_now().strftime("%Y%m%d"):
            _boot_silent[key] = None
            return True
    return False


def check_threshold_alert():
    # 80%/20% 돌파 알림은 정규장(09:00~15:30)에만 - 이후 NXT 시간대에는 보내지
    # 않는다. (5일선 근접 알림은 별도로 20:00까지.)
    now = datetime.now(timezone.utc) + timedelta(hours=9)
    if not (9 * 60 <= now.hour * 60 + now.minute <= 15 * 60 + 30):
        return {"sent": False, "skipped": "outside_regular_session"}

    macro_pct, _, stock_pct, stock_name, _ = _compute_scores()

    macro_events = _update_alert_state("macro", macro_pct)
    stock_events = _update_alert_state("stock", stock_pct)
    silent = _consume_boot_silent("threshold")
    if not macro_events and not stock_events:
        return {"sent": False, "macroPct": macro_pct, "stockPct": stock_pct}
    if silent:
        return {"sent": False, "silent": "boot", "macroPct": macro_pct, "stockPct": stock_pct}

    now = datetime.now(timezone.utc) + timedelta(hours=9)
    lines = [f"⏰ 실시간 알림 · {now.strftime('%m/%d %H:%M')}"]
    for events, pct, label in [
        (macro_events, macro_pct, "매크로 체크"),
        (stock_events, stock_pct, f"종목체크({stock_name})" if stock_pct is not None else "종목 체크"),
    ]:
        for ev in events:
            if ev == "high_cross":
                lines.append(f"🔥 {label} {pct}% - {ALERT_THRESHOLD}% 돌파")
            elif ev == "low_cross":
                lines.append(f"⚠️ {label} {pct}% - {ALERT_LOW_THRESHOLD}% 이하로 하락")

    macro_fire, stock_fire, fire_banner = _fire_tier(macro_pct, stock_pct)
    lines.append("")
    lines.append(f"매크로 체크 {macro_pct}%" + (" " + "🔥" * macro_fire if macro_fire else ""))
    if stock_pct is not None:
        lines.append(f"종목체크({stock_name}) {stock_pct}%" + (" " + "🔥" * stock_fire if stock_fire else ""))
    lines.extend(_kospi_change_headline())
    if fire_banner:
        lines.append(fire_banner)

    text = "\n".join(lines)
    send_telegram_message(text)
    return {"sent": True, "text": text}


# --- 120분봉 RSI 과매도 분할매수 규칙 알림 (rsirule.py) ---
# 감시 종목은 5일선 감시와 같은 방식으로 웹에서 추가/삭제하고 Render 환경변수
# (TELEGRAM_RSI_WATCH_CODES)에 써둔다. 120분봉은 한투 1분봉(주식일별분봉조회)으로
# 키움식(09:00~11:00, 11:00~13:00, 13:00~15:00, 15:00~15:30)으로 직접 만든다.
# 지난 거래일 분봉은 바뀌지 않으므로 메모리+파일(.rsi_min_cache.json)에 캐시한다.
RSI_HISTORY_DAYS = 50   # 거래일 기준 워밍업(RSI 수렴 + 묶음/보유 구간 추적). 통합 하루 6봉이라 ~300봉
_rsi_watch_lock = threading.Lock()
_rsi_watch_codes = [c.strip() for c in os.environ.get("TELEGRAM_RSI_WATCH_CODES", "000660").split(",") if c.strip()]
RSI_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".rsi_min_cache_un.json")
_rsi_day_cache = {}          # {code: {YYYYMMDD: rows}}
_rsi_cache_lock = threading.Lock()
_rsi_fetch_lock = threading.Lock()   # 분봉 수집은 한 번에 하나씩 (한투 호출 폭주 방지)
_rsi_status_cache = {}       # {code: (ts, status)}
_rsi_refreshing = set()
_rsi_done = set()            # 이미 평가한 (날짜, 봉, 종목)
_rsi_done_lock = threading.Lock()
RSI_EVAL_WINDOWS = {         # 봉 마감 +2분부터 40분 동안 평가 (재시작/지연 시 따라잡기)
    "A": (10 * 60 + 2, 10 * 60 + 42),
    "B": (12 * 60 + 2, 12 * 60 + 42),
    "C": (14 * 60 + 2, 14 * 60 + 42),
    "D": (16 * 60 + 2, 16 * 60 + 42),
    "E": (18 * 60 + 2, 18 * 60 + 42),
    "F": (20 * 60 + 2, 20 * 60 + 42),
}
_SLOT_LAST_MINUTE = {"A": "0956", "B": "1156", "C": "1356", "D": "1556", "E": "1756", "F": "1956"}   # 이 분 이후 분봉이 있어야 마감된 것으로 본다
_SLOT_END_MIN = {"A": 10 * 60, "B": 12 * 60, "C": 14 * 60, "D": 16 * 60, "E": 18 * 60, "F": 20 * 60}


def get_rsi_watch_codes():
    with _rsi_watch_lock:
        return list(_rsi_watch_codes)


def add_rsi_watch_code(code):
    with _rsi_watch_lock:
        if code not in _rsi_watch_codes:
            _rsi_watch_codes.append(code)
        codes = list(_rsi_watch_codes)
    _render_set_env_var("TELEGRAM_RSI_WATCH_CODES", ",".join(codes))
    _rsi_refresh_async(code)   # 분봉 이력을 미리 받아둔다
    return codes


def remove_rsi_watch_code(code):
    with _rsi_watch_lock:
        if code in _rsi_watch_codes:
            _rsi_watch_codes.remove(code)
        codes = list(_rsi_watch_codes)
    _render_set_env_var("TELEGRAM_RSI_WATCH_CODES", ",".join(codes))
    return codes


def _fetch_day_minutes(code, date, mkt="UN"):
    """하루치 1분봉 [[HHMM, 시, 고, 저, 종, 거래량], ...]. 기본은 통합(UN=KRX+NXT, 08:00~20:00,
    키움 통합 차트와 같음). 한 번에 120개씩만 주므로 마감부터 거꾸로 이어서 받는다."""
    rows, hour = {}, ("200000" if mkt != "J" else "153000")
    for _ in range(10):
        data = kis_get(
            "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice",
            "FHKST03010230",
            {"FID_COND_MRKT_DIV_CODE": mkt, "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": hour,
             "FID_INPUT_DATE_1": date, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""},
        )
        chunk = [r for r in (data.get("output2") or []) if r.get("stck_bsop_date") == date and r.get("stck_cntg_hour")]
        if not chunk:
            break
        for r in chunk:
            rows[r["stck_cntg_hour"][:4]] = [
                r["stck_cntg_hour"][:4], r.get("stck_oprc"), r.get("stck_hgpr"),
                r.get("stck_lwpr"), r.get("stck_prpr"), r.get("cntg_vol"),
            ]
        oldest = min(r["stck_cntg_hour"] for r in chunk)
        if oldest <= ("080000" if mkt != "J" else "090000") or len(chunk) < 100:
            break
        hh, mm = int(oldest[:2]), int(oldest[2:4])
        hh, mm = (hh, mm - 1) if mm else (hh - 1, 59)
        hour = f"{hh:02d}{mm:02d}00"
    return [rows[k] for k in sorted(rows)]


def _rsi_cache_load():
    try:
        with open(RSI_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _rsi_cache_lock:
            for code, days in data.items():
                _rsi_day_cache.setdefault(code, {}).update(days)
    except Exception:
        pass


def _rsi_cache_save():
    try:
        with _rsi_cache_lock:
            snapshot = json.dumps(_rsi_day_cache)
        with open(RSI_CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(snapshot)
    except Exception:
        pass


def _weekdays_back(upto, n):
    """upto(YYYYMMDD) 포함해 거꾸로 평일 n개 (공휴일은 분봉이 비어 있어 건너뛴다)."""
    d = datetime.strptime(upto, "%Y%m%d")
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return sorted(out)


def _rsi_history(code, upto, ndays):
    """{날짜: 1분봉 rows}. 오늘 이전 날짜는 캐시(휴장일은 빈 리스트)하고, 오늘은 매번 새로 받는다."""
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    out, fetched = {}, False
    with _rsi_fetch_lock:
        for d in _weekdays_back(upto, ndays):
            with _rsi_cache_lock:
                cached = _rsi_day_cache.get(code, {}).get(d)
            if cached is not None and d < today:
                out[d] = cached
                continue
            rows = _fetch_day_minutes(code, d)
            out[d] = rows
            fetched = True
            if d < today:
                with _rsi_cache_lock:
                    _rsi_day_cache.setdefault(code, {})[d] = rows
    if fetched:
        _rsi_cache_save()
    return out


def _last_completed_slot(now):
    """오늘 정규장에서 마감이 확정된 마지막 120분봉(없으면 None)."""
    mins = now.hour * 60 + now.minute
    done = [s for s, end in _SLOT_END_MIN.items() if mins >= end + 1]
    return done[-1] if done else None


def rsi_rule_evaluate(code, date, slot, ndays=RSI_HISTORY_DAYS):
    """date/slot 봉이 막 마감했다고 보고 규칙 이벤트를 계산. -> (events, cur, name)"""
    rows = _rsi_history(code, date, ndays)
    bars = rsirule.build_bars(rows, upto=(date, slot))
    if not bars or (bars[-1]["date"], bars[-1]["slot"]) != (date, slot):
        raise ValueError(f"{date} {slot} 봉 데이터가 없습니다")
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y%m%d")
    if date == today and max((r[0] for r in rows.get(date, [])), default="") < _SLOT_LAST_MINUTE[slot]:
        raise ValueError(f"{date} {slot} 봉이 아직 완성되지 않았습니다")
    events, cur = rsirule.evaluate_bar(bars)
    try:
        name = _local_get(f"/api/stock/quote?code={code}").get("name") or code
    except Exception:
        name = code
    return events, cur, name


def rsi_rule_status(code):
    """웹 표시용 현재 상태. 이력이 아직 없으면 백그라운드로 받기 시작하고 None."""
    cached = _rsi_status_cache.get(code)
    if cached and time.time() - cached[0] < 300:
        return cached[1]
    _rsi_refresh_async(code)
    return cached[1] if cached else None


def _rsi_refresh_async(code):
    with _rsi_done_lock:
        if code in _rsi_refreshing:
            return
        _rsi_refreshing.add(code)

    def work():
        try:
            now = datetime.now(timezone.utc) + timedelta(hours=9)
            today = now.strftime("%Y%m%d")
            rows = _rsi_history(code, today, RSI_HISTORY_DAYS)
            slot = _last_completed_slot(now) if now.weekday() < 5 else "F"
            bars = rsirule.build_bars(rows, upto=(today, slot or ""))
            _rsi_status_cache[code] = (time.time(), rsirule.status_of(bars))
        except Exception as e:
            print(f"rsi status refresh failed for {code}: {e}")
        finally:
            with _rsi_done_lock:
                _rsi_refreshing.discard(code)

    threading.Thread(target=work, daemon=True).start()


def check_rsi_rule_alerts():
    """120분봉이 막 마감한 시각이면 감시 종목마다 규칙 이벤트를 평가해 텔레그램으로 보낸다.
    같은 (날짜, 봉, 종목)은 한 번만 - 스케줄러 스레드와 30분 알림 크론이 둘 다 불러도 안전하다."""
    if os.environ.get("RSI_RULE_ALERTS_OFF", "1") == "1":   # 기본 꺼짐(2026-10-13 사용자 요청). 켜려면 환경변수 RSI_RULE_ALERTS_OFF=0
        return {"checked": False, "off": True}
    now = datetime.now(timezone.utc) + timedelta(hours=9)
    if now.weekday() >= 5 or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return {"checked": False}
    mins = now.hour * 60 + now.minute
    due = [s for s, (a, b) in RSI_EVAL_WINDOWS.items() if a <= mins <= b]
    if not due or not is_krx_trading_day():
        return {"checked": False}
    date = now.strftime("%Y%m%d")
    sent = []
    for slot in due:
        for code in get_rsi_watch_codes():
            key = (date, slot, code)
            with _rsi_done_lock:
                if key in _rsi_done:
                    continue
            try:
                events, cur, name = rsi_rule_evaluate(code, date, slot)
                text = rsirule.format_message(name, cur, events)
                if text:
                    send_telegram_message(text)
                    sent.append({"code": code, "slot": slot, "events": [e["kind"] for e in events]})
                with _rsi_done_lock:
                    _rsi_done.add(key)
                _rsi_status_cache[code] = (time.time(), rsirule.status_of(
                    rsirule.build_bars(_rsi_history(code, date, RSI_HISTORY_DAYS), upto=(date, slot))))
            except Exception as e:
                print(f"rsi rule check failed for {code} {slot}: {e}")
    return {"checked": True, "sent": sent}


# --- 정시 요약 / 점수 기록을 서버 안 스케줄러로 (Render 유료 인스턴스 = 항상 켜짐) ---
# GitHub Actions 크론은 10~30분 늦거나 아예 안 도는 날이 있어서(2026-10-13 아침 요약 누락),
# 서버가 직접 시각을 맞춘다. GitHub 크론은 백업으로 남겨두되, 이미 보낸 슬롯이면 서버가 건너뛴다.
# 2026-12-14 사용자 요청으로 줄임: 12:10·17:10 삭제. 15:10은 15:00 종베 직전 알림(신호등·장세)을 합친 메시지,
# 19:40은 점수·변화만 담은 짧은 메시지(build_dashboard_summary_text 참고).
SUMMARY_SLOTS = ((9, 10), (15, 10), (19, 40))   # KST
SCORE_LOG_SLOTS = {"1510": "close", "1940": "extended"}
SUMMARY_WINDOW_MIN = 30     # 슬롯 시각 + 30분 안이면 그 슬롯으로 본다(재시작/지연 따라잡기)
_summary_done = set()       # (YYYYMMDD, "HHMM") - 보냈거나 보내는 중
_summary_attempts = {}
_summary_lock = threading.Lock()
_score_snap = {}            # {("YYYY-MM-DD", "close"|"extended"): row}


def _summary_slot_due(now, window=SUMMARY_WINDOW_MIN):
    """지금 시각이 속한 정시 슬롯 = 가장 최근 슬롯 시각부터 window분 안이면 그 슬롯, 아니면 None."""
    mins = now.hour * 60 + now.minute
    best = None
    for h, m in SUMMARY_SLOTS:
        if h * 60 + m <= mins <= h * 60 + m + window:
            best = f"{h:02d}{m:02d}"
    return best


def claim_summary_slot(now, window=SUMMARY_WINDOW_MIN):
    """지금 시각의 정시 슬롯을 선점한다. -> (slot, fresh). slot이 None이면 정시 구간이 아님.
    fresh가 False면 이미 보낸 슬롯. GitHub 크론 호출은 지연(최대 1시간쯤)을 감안해 window를 크게 준다."""
    slot = _summary_slot_due(now, window)
    if not slot:
        return None, False
    key = (now.strftime("%Y%m%d"), slot)
    with _summary_lock:
        if key in _summary_done:
            return slot, False
        _summary_done.add(key)
    return slot, True


def release_summary_slot(now, slot):
    with _summary_lock:
        _summary_done.discard((now.strftime("%Y%m%d"), slot))


def _summary_scheduler():
    # 서버가 정시 슬롯 구간(슬롯 시각 +30분) 안에 켜졌다면 그 슬롯은 이미 처리됐다고 본다 - 재시작 때마다
    # 방금 보낸 정시 요약이 다시 나가는 걸 막는다(메모리 기록이 비기 때문). 그 사이 정말 서버가 죽어 있었다면
    # 그 슬롯은 건너뛰게 되지만, 항상 켜진 유료 인스턴스에서는 드물다.
    boot = _kst_now()
    if boot.weekday() < 5:
        slot = _summary_slot_due(boot)
        if slot:
            with _summary_lock:
                _summary_done.add((boot.strftime("%Y%m%d"), slot))
            print(f"summary slot {slot} marked as handled at boot")
    while True:
        try:
            now = datetime.now(timezone.utc) + timedelta(hours=9)
            if now.weekday() < 5 and _summary_slot_due(now) and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID \
                    and is_krx_trading_day():
                slot, fresh = claim_summary_slot(now)
                if slot and fresh:
                    key = (now.strftime("%Y%m%d"), slot)
                    try:
                        # 점수 기록용 스냅샷은 정시에 계산해 둔다(요약과 같은 점수, 60초 캐시 공유).
                        if slot in SCORE_LOG_SLOTS:
                            row = build_score_snapshot(SCORE_LOG_SLOTS[slot])
                            _score_snap[(row["date"], row["slot"])] = row
                        send_telegram_message(build_dashboard_summary_text())
                        print(f"summary sent {key}")
                    except Exception as e:
                        release_summary_slot(now, slot)
                        n = _summary_attempts.get(key, 0) + 1
                        _summary_attempts[key] = n
                        print(f"summary failed {key} attempt {n}: {e}")
                        if n >= 3:                  # 계속 실패하면 이 슬롯은 포기(GitHub 백업이 시도할 수 있음)
                            with _summary_lock:
                                _summary_done.add(key)
                        time.sleep(60)
        except Exception as e:
            print(f"summary scheduler error: {e}")
        time.sleep(20)


# --- 임계값(80/20%) 알림 + 5일선 근접 알림을 서버 안 스케줄러로 (30분 간격, 09:00~20:00) ---
# 둘 다 "하루 한 번/상태 기계"로 중복을 막으므로 GitHub 크론(threshold-alert.yml)이 백업으로 같이 불러도
# 같은 알림이 두 번 나가지 않는다. 서버가 켜지는 순간 이번 30분 구간을 아직 안 돌았으면 바로 한 번 돈다(따라잡기).
_alert_last_slot = {"key": None}


def run_alert_checks():
    """임계값 알림 + 5일선 근접 알림 한 번. 정규장 제한 등은 각 함수가 알아서 처리한다."""
    out = {}
    try:
        out["threshold"] = check_threshold_alert()
    except Exception as e:
        out["threshold"] = {"error": str(e)}
        print(f"threshold alert failed: {e}")
    try:
        out["ma"] = check_ma_proximity_alert()
    except Exception as e:
        out["ma"] = {"error": str(e)}
        print(f"ma alert failed: {e}")
    return out


def _alert_scheduler():
    while True:
        try:
            now = datetime.now(timezone.utc) + timedelta(hours=9)
            mins = now.hour * 60 + now.minute
            if now.weekday() < 5 and 9 * 60 <= mins <= 20 * 60 and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                key = (now.strftime("%Y%m%d"), mins // 30)
                if key != _alert_last_slot["key"] and is_krx_trading_day():
                    _alert_last_slot["key"] = key
                    run_alert_checks()
        except Exception as e:
            print(f"alert scheduler error: {e}")
        time.sleep(20)


# --- 장세(상승/횡보/하락) 규칙 복기 알림 ---
# 사용자의 매매 규칙(매매일지로 정리한 것)을 지수 장세에 맞춰 가끔 텔레그램으로 되새겨 준다.
# 장세는 코스피 일봉 종가로 판정한다(장중 값은 흔들려서 쓰지 않음, 확정된 날만).
#  - 하락장: 최근 60거래일 고점 대비 -7% 이하 (사용자 지정)
#  - 상승장: 하락장이 아니고, 지수>5일선·20일선 이고 5일선>20일선>60일선
#  - 횡보장: 그 외
# 하루 판정이 왔다갔다 하지 않게 **이틀 연속 같은 판정일 때만 전환**한다. 판정은 일봉 이력에서 매번 다시
# 계산하므로(상태 저장 없음) 서버가 재시작돼도 같은 결과.
# 알림: ① 아침 08:40(전일 종가 기준) ② 오후 15:00(오늘 장중가 기준, 신호등 포함). 장세 전환 단독 알림은 없음.
REGIME_DROP_PCT = -7.0
REGIME_HIGH_WINDOW = 60
REGIME_LABEL = {"up": "상승장", "side": "횡보장", "down": "하락장"}
REGIME_EMOJI = {"up": "📈", "side": "↔️", "down": "📉"}
# 장세별 규칙 문구(사용자 확정, 2026-10-23). 각 장세는 (제목, [규칙...]) 묶음의 목록이다. 아침(중단)/15:00/장세 전환 알림이 같은 문구를 쓴다.
REGIME_RULES = {
    "down": [
        ("하락장 규칙", [
            "하락할 때 반등매매를 노리고 들어가지 않는다. 수익본적이 거의 없다. (욕심 = 손실)",
            "하락장에는 돌파매매 안 통한다.",
        ]),
        ("하락장 반등을 노려본다면!", [
            "추세하락 반등 신호: 신용매물 감소(신용은 하루 뒤 15시 집계) + 개인 매물 1조 이상 + 외국인 매수",
            "일봉 반등은 지수 3일선 위 + 종목 3·5일선 위로 올라탈 때",
            "하락 후 반등 양봉이 크게 나와 전일 하락분 위로 올라왔다면 종베 금지",
            "하락 후 반등 양봉이 나와도 퐁당퐁당 확률 높음. 이때는 저점 음봉에 분할 매수 해볼것(비중 약하게)",
        ]),
    ],
    "side": [
        ("횡보장 규칙", [
            "주도주 - 15분봉 60,120선 골든크로스 되돌림시 현금 베팅",
            "지수 반등후 추세를 보고 상승, 하락 채널 확인 후 진입한다",
            "채널 상단에서는 비중 축소, 채널 하단에서는 현금비중.",
            "하단 지지를 못할경우 칼손절",
            "전고 갱신후 3·5일선 지지 일봉이 나온 뒤, 종베 -> 상승 확률이 높다",
            "손실 본 날 복수매매 금지",
        ]),
    ],
    "up": [
        ("상승장 규칙", [
            "이평선이 정배열이고 지수가 5일선 위일때 -> 주도주에 비중베팅",
            "고가 형성 후 3·5일선 지지 일봉이 나오면 비중베팅, 또 신고가 상승 확률이 높다",
            "종목이 신고가 + 장후 NXT 상승 패턴이면 종베",
            "장중 매수는 3분봉 20선에서",
            "올라갈 때는 돌파턴, 당일 흐름을 빠르게 파악",
        ]),
        ("주도주 첫하락", [
            "주도주 첫 하락은 3일선(10분봉 117선)·5일선(15분봉 120선) 반등을 노린다",
            "주도주 - 15분봉 60,120선 골든크로스 되돌림시 베팅",
        ]),
    ],
}
# 장세 알림은 하루 두 번(2026-10-23 확정): 아침 08:40(전일 종가 기준 장세) + 오후 15:00(오늘 장중 코스피 기준 장세·신호등).
# 장세 전환만 따로 보내던 알림은 없앴다(전환이 있으면 두 알림에 "🔔 장세 전환" 줄이 붙는다).
# 2026-12-14: 15:00 "pre" 알림은 15:10 정시 요약에 합쳤다(스케줄에서 뺌, /api/ops/regime?kind=pre 확인용으로만 남김).
# 아침 알림은 장세 한 줄만, 규칙 문구는 장세가 바뀐 날에만 붙인다.
REGIME_SLOTS = {"morning": (8 * 60 + 40, 9 * 60 + 10)}
_regime_done = set()
_regime_lock = threading.Lock()


def _regime_of(closes):
    """closes(오름차순, 마지막이 기준일)로 그날의 장세 판정. 데이터가 모자라면 None."""
    if len(closes) < 61:
        return None
    last = closes[-1]
    high = max(closes[-REGIME_HIGH_WINDOW:])
    dd = (last / high - 1) * 100
    if dd <= REGIME_DROP_PCT:
        return "down"
    ma5, ma20, ma60 = (_rolling_ma(closes, n)[-1] for n in (5, 20, 60))
    if last > ma5 and last > ma20 and ma5 > ma20 > ma60:
        return "up"
    return "side"


def compute_regime(include_today=False):
    """확정된 일봉으로 장세를 계산. include_today=False면 오늘 봉(장중)은 뺀다."""
    rows = naver_daily_closes("KOSPI")
    today = _kst_now().strftime("%Y-%m-%d")
    if not include_today:
        rows = [r for r in rows if r["date"] != today]
    closes = [r["close"] for r in rows]
    dates = [r["date"] for r in rows]
    # 최근 15거래일의 하루짜리 판정 → 이틀 연속 같은 판정일 때만 전환
    n = min(15, len(closes) - 60)
    if n < 2:
        raise ValueError("일봉 이력이 모자랍니다")
    daily = [(dates[i], _regime_of(closes[: i + 1])) for i in range(len(closes) - n, len(closes))]
    confirmed, history = daily[0][1], []
    for k in range(1, len(daily)):
        prev_confirmed = confirmed
        if daily[k][1] != confirmed and daily[k][1] == daily[k - 1][1]:
            confirmed = daily[k][1]
        history.append((daily[k][0], confirmed, prev_confirmed))
    last_date, regime, prev_regime = history[-1]
    changed = regime != prev_regime
    last = closes[-1]
    high = max(closes[-REGIME_HIGH_WINDOW:])
    return {
        "regime": regime, "changed": changed, "prev": prev_regime, "date": last_date,
        "close": last, "high": high, "drawdown": (last / high - 1) * 100,
        "dayRegime": daily[-1][1],
    }


def jongbae_state(include_today=True):
    """종베 직전 신호등(코스피 5일선·20일선 기준). 매매일지 분석 결과: 5일선이 종베 가부를 가르고 20일선은 그 안에서 기대의 크기를 가른다.
    level: green(베팅가능 = 5일선 위 & 20일선 위) / yellow(소액 = 5일선 위 & 20일선 아래) / red(쉼 = 5일선 아래).
    마지막 값이 오늘이면 장중가로 판정(종가 확정 전 근사), 아니면 전일 종가 기준. 못 만들면 None."""
    rows = naver_daily_closes("KOSPI")
    today = _kst_now().strftime("%Y-%m-%d")
    if not include_today:       # 아침 알림: 오늘 행을 빼고 전일 종가까지 확정된 값으로 판정
        rows = [r for r in rows if r["date"] != today]
    closes = [r["close"] for r in rows if r.get("close") is not None]
    if len(closes) < 20:
        return None
    live = include_today and rows[-1]["date"] == today
    price = closes[-1]
    ma5 = sum(closes[-5:]) / 5
    ma20 = sum(closes[-20:]) / 20
    if price < ma5:
        level, emoji, label = "red", "🔴", "쉼 (5일선 아래)"
    elif price < ma20:
        level, emoji, label = "yellow", "🟡", "소액 (5일선 위, 20일선 아래)"
    else:
        level, emoji, label = "green", "🟢", "베팅가능 (5일선·20일선 위)"
    return {"level": level, "emoji": emoji, "label": label, "price": price, "ma5": ma5, "ma20": ma20,
            "basis": "장중가" if live else "전일 종가"}


def jongbae_light(state=None):
    s = state or jongbae_state()
    if not s:
        return None
    return [f"🚦 종베 신호등: {s['emoji']} {s['label']}",
            f"   코스피 {s['price']:,.0f} ({s['basis']}) · 5일선 {s['ma5']:,.0f} · 20일선 {s['ma20']:,.0f}"]


def _rules_lines(regime):
    out = []
    for title, items in REGIME_RULES[regime]:
        if out:
            out.append("")
        out.append(f"📌 {title}")
        out.extend(f" · {t}" for t in items)
    return out


def build_jongbae_pre_message(info, state, today_live=None):
    """15:00 종베 직전 알림(짧은 형태): 신호등 + 장세 한 줄 + 장세별 규칙."""
    r = info["regime"]
    dd = today_live["drawdown"] if today_live else info["drawdown"]
    lines = [f"🧭 종베 직전 15:00 · {_kst_now().strftime('%m/%d')}",
             f"🚦 {state['emoji']} {state['label']}"]
    if info["changed"]:
        lines.append(f"🔔 장세 전환: {REGIME_LABEL[info['prev']]} → {REGIME_LABEL[r]}")
    lines.append(f"{REGIME_EMOJI[r]} {REGIME_LABEL[r]} · 코스피 {state['price']:,.0f} · 고점 대비 {dd:+.1f}%")
    lines.append("")
    lines.extend(_rules_lines(r))
    return "\n".join(lines)


def build_regime_message(kind, info, today_live=None):
    """kind: morning | pre | change. 평문."""
    now = _kst_now()
    r = info["regime"]
    head = {"morning": "🧭 종베규칙 · 아침 08:40", "pre": "🧭 종베규칙 · 종베 직전 15:00", "change": "🔔 종베규칙 · 장세 전환"}[kind]
    if kind == "pre":
        try:
            state = jongbae_state()
        except Exception:
            state = None
        if state:
            return build_jongbae_pre_message(info, state, today_live)
    lines = [f"{head} · {now.strftime('%m/%d')}"]
    if kind == "morning":
        try:
            ms = jongbae_state(include_today=False)
        except Exception:
            ms = None
        if ms:
            lines.append(f"🚦 {ms['emoji']} {ms['label']} (전일 종가 기준)")
    if kind == "change" or info["changed"]:
        lines.append(f"{REGIME_EMOJI[info['prev']]} {REGIME_LABEL[info['prev']]} → {REGIME_EMOJI[r]} {REGIME_LABEL[r]} 전환 ({info['date'][5:].replace('-', '/')} 종가 기준)")
    else:
        lines.append(f"{REGIME_EMOJI[r]} 지금은 {REGIME_LABEL[r]}")
    lines.append(f"코스피 {info['close']:,.0f} · 60일 고점 {info['high']:,.0f} 대비 {info['drawdown']:+.1f}%")
    if today_live is not None and kind == "pre":
        lines.append(f"오늘 장중 {today_live['close']:,.0f} ({today_live['pct']:+.2f}%) · 고점 대비 {today_live['drawdown']:+.1f}%")
    if kind != "morning" or info["changed"]:   # 아침에는 매일 같은 규칙 문구를 반복하지 않는다(전환된 날만)
        lines.append("")
        lines.extend(_rules_lines(r))
    return "\n".join(lines)


def _regime_today_live():
    rows = naver_daily_closes("KOSPI")
    today = _kst_now().strftime("%Y-%m-%d")
    if len(rows) < 2 or rows[-1]["date"] != today:
        return None
    closes = [r["close"] for r in rows]
    high = max(closes[-REGIME_HIGH_WINDOW:])
    return {"close": closes[-1], "pct": (closes[-1] / closes[-2] - 1) * 100, "drawdown": (closes[-1] / high - 1) * 100}


def regime_message_for(kind):
    """kind에 맞는 메시지(없으면 None). change는 오늘 마감으로 전환이 확정된 때만."""
    if kind == "change":
        info = compute_regime(include_today=True)
        if not info["changed"] or info["date"] != _kst_now().strftime("%Y-%m-%d"):
            return None
        return build_regime_message("change", info)
    if kind == "pre":
        # 15:00: 오늘 장중 코스피를 오늘 종가 자리에 넣고 판정(네이버 일봉의 마지막 행이 장중가)
        return build_regime_message(kind, compute_regime(include_today=True), None)
    return build_regime_message(kind, compute_regime(include_today=False), None)   # 아침: 전일 종가까지 확정된 일봉


def _regime_slot_due(now):
    mins = now.hour * 60 + now.minute
    return [k for k, (a, b) in REGIME_SLOTS.items() if a <= mins <= b]


def _regime_scheduler():
    boot = _kst_now()
    if boot.weekday() < 5:     # 재시작 직후에는 이미 열려 있는 구간을 처리된 것으로 본다(중복 방지)
        with _regime_lock:
            for k in _regime_slot_due(boot):
                _regime_done.add((boot.strftime("%Y%m%d"), k))
    while True:
        try:
            now = _kst_now()
            if now.weekday() < 5 and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                for kind in _regime_slot_due(now):
                    key = (now.strftime("%Y%m%d"), kind)
                    with _regime_lock:
                        if key in _regime_done:
                            continue
                        _regime_done.add(key)
                    if not is_krx_trading_day():
                        continue
                    try:
                        text = regime_message_for(kind)
                        if text:
                            send_telegram_message(text)
                            print(f"regime message sent: {kind}")
                    except Exception as e:
                        with _regime_lock:
                            _regime_done.discard(key)    # 다음 루프에 다시 시도(창 안에서만)
                        print(f"regime message failed {kind}: {e}")
                        time.sleep(60)
        except Exception as e:
            print(f"regime scheduler error: {e}")
        time.sleep(20)


def _rsi_scheduler():
    # 서버가 켜지자마자 분봉 이력을 받아둔다(처음 60거래일은 한투 호출이 많아 1~3분 걸려서,
    # 첫 봉 마감 때 받기 시작하면 알림이 늦는다).
    for code in get_rsi_watch_codes():
        _rsi_refresh_async(code)
    while True:
        try:
            check_rsi_rule_alerts()
        except Exception as e:
            print(f"rsi scheduler error: {e}")
        time.sleep(20)


# --- 5일선 근접 알림 (09:00~20:00, KRX 거래시간) ---
# 종목이 "5일선 위"에 있다가 5일선 쪽으로 가까워질 때만 알린다 (5일선 아래에서
# 올라오는 경우는 제외 - 사용자가 명시적으로 그건 보고 싶지 않다고 함). 감시
# 종목 목록은 웹페이지 하단에서 추가/삭제 가능 - 메모리에 들고 있다가 바뀔
# 때마다 Render 환경변수(TELEGRAM_MA_WATCH_CODES)에도 써둬서 재배포돼도
# 유지된다 (KIS 토큰 캐싱과 같은 패턴). 히스테리시스 1%p: 5일선 위로 1%
# 이내까지 가까워지면 알리고, 2% 넘게 다시 멀어지거나(또는 5일선 아래로
# 내려가거나) 해야 리셋. 5일선 아래로 내려갔다가 올라오는 건 "위에서 접근"이
# 아니므로, 한 번 2% 넘게 위로 올라간 뒤에야 다시 알린다.
MA_NEAR_PCT = 1.0
MA_RESET_PCT = 2.0

_ma_watch_lock = threading.Lock()
_ma_watch_codes = [c.strip() for c in os.environ.get("TELEGRAM_MA_WATCH_CODES", "000660,036540").split(",") if c.strip()]

_ma_alert_state = {}
_ma_alert_state_lock = threading.Lock()


def get_ma_watch_codes():
    with _ma_watch_lock:
        return list(_ma_watch_codes)


def add_ma_watch_code(code):
    with _ma_watch_lock:
        if code not in _ma_watch_codes:
            _ma_watch_codes.append(code)
        codes = list(_ma_watch_codes)
    _render_set_env_var("TELEGRAM_MA_WATCH_CODES", ",".join(codes))
    return codes


def remove_ma_watch_code(code):
    with _ma_watch_lock:
        if code in _ma_watch_codes:
            _ma_watch_codes.remove(code)
        with _ma_alert_state_lock:
            _ma_alert_state.pop(code, None)
        codes = list(_ma_watch_codes)
    _render_set_env_var("TELEGRAM_MA_WATCH_CODES", ",".join(codes))
    return codes


def _update_ma_near_state(code, diff_pct):
    """diff_pct = (price - ma5) / ma5 * 100. True only when price *comes down
    toward* MA5 from above (a rebound up from below the line must not fire).
    States: None (unknown, e.g. just after a restart), "armed" (was clearly
    above), "fired" (alerted, waiting to get clearly above again), "below"
    (under the line - a bounce back above it doesn't count as approaching
    from above until it has first gone clearly above)."""
    with _ma_alert_state_lock:
        state = _ma_alert_state.get(code)
        if diff_pct <= 0:
            _ma_alert_state[code] = "below"
        elif diff_pct > MA_RESET_PCT:
            _ma_alert_state[code] = "armed"
        elif diff_pct <= MA_NEAR_PCT and state in (None, "armed"):
            _ma_alert_state[code] = "fired"
            return True
    return False


def _kis_current_price(code):
    # 주식현재가 시세: UN = KRX+NXT 통합이라 15:30 이후 NXT 거래 구간도 반영된다.
    data = kis_get(
        "/uapi/domestic-stock/v1/quotations/inquire-price",
        "FHKST01010100",
        {"FID_COND_MRKT_DIV_CODE": "UN", "FID_INPUT_ISCD": code},
    )
    return float(data["output"]["stck_prpr"])


def check_ma_proximity_alert():
    now = datetime.now(timezone.utc) + timedelta(hours=9)
    market_open = now.replace(hour=9, minute=0, second=0, microsecond=0)
    market_close = now.replace(hour=20, minute=0, second=59, microsecond=0)
    if not (market_open <= now <= market_close):
        return {"checked": False}

    today = now.strftime("%Y-%m-%d")
    events = []
    detail = {}
    silent = _consume_boot_silent("ma")
    for code in get_ma_watch_codes():
        try:
            quote = _local_get(f"/api/stock/quote?code={code}")
            hist = _local_get(f"/api/stock/history?code={code}")
            rows = [c for c in hist.get("closes", []) if c.get("close") is not None]
            closes = [c["close"] for c in rows]
            if len(closes) < 5:
                continue
            # 현재가는 한투(통합)에서 받고, 실패하면 네이버 값으로 대신한다.
            # 5일선은 네이버 일봉 종가로 계산하되 오늘 봉은 그 현재가로 바꿔 넣는다.
            source = "kis"
            try:
                price = _kis_current_price(code)
            except Exception:
                price, source = quote["price"], "naver"
            if rows[-1].get("date") == today:
                closes[-1] = price
            else:
                closes.append(price)
            ma5 = _rolling_ma(closes, 5)[-1]
            name = quote.get("name") or code
            diff_pct = (price - ma5) / ma5 * 100
            detail[code] = {"price": price, "ma5": round(ma5, 1), "diffPct": round(diff_pct, 2), "source": source}
            if _update_ma_near_state(code, diff_pct):
                events.append(f"📍 {name} 5일선 근접 - 현재가 {price:,.0f} / 5일선 {ma5:,.0f} (+{diff_pct:.2f}%)")
        except Exception:
            continue

    if not events:
        return {"sent": False, "detail": detail}
    if silent:
        return {"sent": False, "silent": "boot", "detail": detail}

    text = "\n".join([f"📍 5일선 근접 알림 · {now.strftime('%m/%d %H:%M')}", "", *events])
    send_telegram_message(text)
    return {"sent": True, "text": text, "detail": detail}


# --- N형 돌파 알림 (3분봉, 2026-12-18 사용자 요청) ---
# 일봉상 하락하던 종목이 돌아서는 날, 3분봉에서 오전에 빠졌다가 09:30~10:00에 반등 고점을 만들고
# 다시 빠진 뒤 그 고점을 넘는 모양(N형 돌파)을 잡는다. 판정은 nbreak.py.
# 감시 종목은 5일선 감시처럼 종베 페이지에서 넣고 빼며 Render 환경변수(TELEGRAM_NBREAK_WATCH_CODES)에 써둔다.
# 3분봉이 마감될 때마다(+20초) KRX(J) 1분봉을 받아 판정하고, 종목마다 하루 한 번 보낸다.
# 재시작으로 '보냄' 기록이 사라져도 중복이 안 나게, 돌파 봉이 최근 6분 안에 마감된 경우에만 보낸다.
_nb_watch_lock = threading.Lock()
_nb_watch_codes = [c.strip() for c in os.environ.get("TELEGRAM_NBREAK_WATCH_CODES", "").split(",") if c.strip()]
_nb_sent = set()             # (YYYYMMDD, code)
_nb_status = {}              # {code: (ts, result)} 화면 표시용
NB_FRESH_MIN = 6


def get_nb_watch_codes():
    with _nb_watch_lock:
        return list(_nb_watch_codes)


def add_nb_watch_code(code):
    with _nb_watch_lock:
        if code not in _nb_watch_codes:
            _nb_watch_codes.append(code)
        codes = list(_nb_watch_codes)
    _render_set_env_var("TELEGRAM_NBREAK_WATCH_CODES", ",".join(codes))
    return codes


def remove_nb_watch_code(code):
    with _nb_watch_lock:
        if code in _nb_watch_codes:
            _nb_watch_codes.remove(code)
        codes = list(_nb_watch_codes)
    _nb_status.pop(code, None)
    _render_set_env_var("TELEGRAM_NBREAK_WATCH_CODES", ",".join(codes))
    return codes


def nb_evaluate(code, date, now_hhmm=None):
    rows = _fetch_day_minutes(code, date, mkt="J")
    return nbreak.evaluate(rows, now_hhmm)


def check_nbreak_alerts(now=None):
    now = now or _kst_now()
    mins = now.hour * 60 + now.minute
    if now.weekday() >= 5 or not (10 * 60 + 3 <= mins <= 15 * 60 + 21) or not is_krx_trading_day():
        return {"checked": False}
    date = now.strftime("%Y%m%d")
    now_hhmm = now.strftime("%H%M")
    sent = []
    for code in get_nb_watch_codes():
        if (date, code) in _nb_sent:
            continue
        try:
            res = nb_evaluate(code, date, now_hhmm)
            _nb_status[code] = (time.time(), res)
            b = res.get("breakout")
            if not b:
                continue
            bar_end = int(b["start"][:2]) * 60 + int(b["start"][2:]) + 3
            _nb_sent.add((date, code))
            if mins - bar_end > NB_FRESH_MIN:
                continue          # 재시작 전에 이미 지나간 돌파 - 보내지 않는다
            try:
                name = _local_get(f"/api/stock/quote?code={code}").get("name") or code
            except Exception:
                name = code
            send_telegram_message(nbreak.format_message(name, code, res, now.strftime("%m/%d")))
            sent.append(code)
        except Exception as e:
            print(f"nbreak check failed for {code}: {e}")
    return {"checked": True, "sent": sent}


def _nbreak_scheduler():
    last = None
    while True:
        try:
            now = _kst_now()
            mins = now.hour * 60 + now.minute
            # 3분봉 마감(09:00 기준 3분 단위) 뒤 20초가 지나면 한 번
            key = (now.strftime("%Y%m%d"), (mins - 540) // 3)
            if now.second >= 20 and key != last and TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID and get_nb_watch_codes():
                last = key
                check_nbreak_alerts(now)
        except Exception as e:
            print(f"nbreak scheduler error: {e}")
        time.sleep(10)


# 신호등별 가중치(%) - 합계 각각 100. index.html의 WEIGHTS와 반드시 같은 값으로
# 유지할 것(화면과 텔레그램의 매크로/종목 체크 %가 어긋나지 않게).
SCORE_WEIGHTS = {
    "macro": {"ndq": 20, "kospiMa5": 15, "kospiDir": 15, "kospiFlow": 15, "tnx": 15, "wti": 10, "btc": 10},
    "stock": {"program": 20, "liveFlow": 20, "chart": 20, "candle": 15, "krSector": 15, "usSector": 10},
}


def _score_for(signal):
    return {"green": 20, "yellow": 10, "orange": 5, "red": 0}.get(signal, 10)


def _weighted_pct(items):
    """items: [(signal, weight)] - 데이터 없는 신호는 아예 넣지 않으면 나머지
    비중으로 다시 계산된다."""
    max_score = sum(w * 20 for _, w in items)
    if not max_score:
        return None
    return round(sum(w * _score_for(s) for s, w in items) / max_score * 100)


def _local_get(path):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", headers={"X-Internal-Token": INTERNAL_TOKEN})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _dir_of(diff):
    if diff > 0.0005:
        return "up"
    if diff < -0.0005:
        return "down"
    return "flat"


def _signal_for_dir(dir_, sentiment):
    if dir_ == "flat":
        return "yellow"
    favorable = (dir_ == "down") if sentiment == "inverse" else (dir_ == "up")
    return "green" if favorable else "red"


def _rolling_ma(values, period):
    out = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def _rank_index(price, ma_list):
    items = [("__price__", price)] + ma_list
    items.sort(key=lambda it: -it[1])
    return next(i for i, (label, _) in enumerate(items) if label == "__price__")


def _format_rank_chain(price, ma_list, price_label):
    items = [(price_label, price)] + [(label + "일선", val) for label, val in ma_list]
    items.sort(key=lambda it: -it[1])
    return ">".join(label for label, _ in items)


def _describe_rank_change(last, ma_list, prev_last, prev_ma_list):
    crossed_up, crossed_down = [], []
    for (label, val), (_, prev_val) in zip(ma_list, prev_ma_list):
        was_above = prev_last > prev_val
        is_above = last > val
        if is_above and not was_above:
            crossed_up.append(label + "일선")
        elif not is_above and was_above:
            crossed_down.append(label + "일선")
    if crossed_up and crossed_down:
        return f"{'·'.join(crossed_up)} 돌파, {'·'.join(crossed_down)} 이탈"
    if crossed_up:
        return f"{'·'.join(crossed_up)} 상향 돌파"
    if crossed_down:
        return f"{'·'.join(crossed_down)} 하향 돌파"
    steps = _rank_index(prev_last, prev_ma_list) - _rank_index(last, ma_list)
    if steps > 0:
        return f"어제보다 {steps}단계 상승"
    if steps < 0:
        return f"어제보다 {-steps}단계 하락"
    return "어제와 동일한 위치"


def _ma_state(closes):
    """Returns (last, ma_list, prev_last, prev_ma_list, have_prev) or None if
    there isn't enough history for a 120-day MA."""
    if len(closes) < 120:
        return None
    periods = [3, 5, 10, 20, 60, 120]   # 3일선 추가(2026-10-14, 화면의 이평선 순위/신호와 같게 유지)
    arrs = {p: _rolling_ma(closes, p) for p in periods}
    last = closes[-1]
    ma_list = [(str(p), arrs[p][-1]) for p in periods]
    prev_idx = len(closes) - 2
    prev_last = closes[prev_idx] if prev_idx >= 0 else None
    prev_ma_list = [(str(p), arrs[p][prev_idx]) for p in periods] if prev_idx >= 0 else []
    have_prev = prev_idx >= 0 and prev_last is not None and all(v is not None for _, v in prev_ma_list)
    return last, ma_list, prev_last, prev_ma_list, have_prev


_MA_ORDER = ("3", "5", "10", "20", "60", "120")


def _ma_pair_states(ma_list):
    """이웃한 이평선끼리(3-5, 5-10, ...) 정배열(단기선이 위)이면 True. 화면(index.html maPairStates)과 같은 규칙."""
    v = dict(ma_list)
    return [(a, b, v[a] > v[b]) for a, b in zip(_MA_ORDER, _MA_ORDER[1:])]


def _align_summary(states):
    """'전부 역배열 (3<5<...)' 또는 '🔺3>5 정배열 · 🔽5<10<20<60<120 역배열' (정배열 🔺빨강, 역배열 🔽파랑)."""
    if all(not up for _, _, up in states):
        return f"🔽전부 역배열 ({'<'.join(_MA_ORDER)})"
    if all(up for _, _, up in states):
        return f"🔺전부 정배열 ({'>'.join(_MA_ORDER)})"
    parts, i = [], 0
    while i < len(states):
        j = i
        while j + 1 < len(states) and states[j + 1][2] == states[i][2]:
            j += 1
        up = states[i][2]
        names = [states[i][0]] + [s[1] for s in states[i:j + 1]]
        parts.append(f"{'🔺' if up else '🔽'}{('>' if up else '<').join(names)} {'정배열' if up else '역배열'}")
        i = j + 1
    return " · ".join(parts)


def _align_changes(states, prev_states):
    """어제와 달라진 이웃 관계만: '3<5 역배열 전환' / '3>5 정배열 전환'."""
    return [f"{a}{'>' if up else '<'}{b} {'정배열' if up else '역배열'} 전환"
            for (a, b, up), (_, _, pup) in zip(states, prev_states) if up != pup]


def _kospi_change_headline():
    """상단 강조 줄들: 종베 코스피 카드의 변화 뱃지(예: 3일선·5일선 하향 돌파, 3<5 역배열 전환)와
    오늘 이평선 배열 요약(오늘: 🔽전부 역배열 ...). 줄 리스트, 못 만들면 []."""
    try:
        hist = _local_get("/api/kospi/history")
        closes = [c["close"] for c in hist.get("closes", []) if c.get("close") is not None]
        state = _ma_state(closes)
        if not state:
            return []
        last, ma_list, prev_last, prev_ma_list, have_prev = state
        out = [""]   # 매크로/종목 % 줄과 한 줄 띄움
        if have_prev:
            items = [_describe_rank_change(last, ma_list, prev_last, prev_ma_list)]
            items += _align_changes(_ma_pair_states(ma_list), _ma_pair_states(prev_ma_list))
            out.append("📢 코스피 변화: " + " / ".join(items))
        out.append(f"오늘: {_align_summary(_ma_pair_states(ma_list))}")
        return out
    except Exception:
        return []


def _macro_instrument_line(label, symbol, sentiment, prefix, decimals):
    data = _local_get(f"/api/quote?symbol={urllib.parse.quote(symbol, safe='')}&range=1d&interval=2m")
    meta = data["chart"]["result"][0]["meta"]
    price = meta["regularMarketPrice"]
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    diff = price - prev
    dir_ = _dir_of(diff)
    signal = _signal_for_dir(dir_, sentiment)
    pct = (diff / prev * 100) if prev else 0
    arrow = "▲" if dir_ == "up" else ("▼" if dir_ == "down" else "-")
    price_fmt = f"{price:.{decimals}f}" if decimals else f"{price:,.0f}"
    return signal, f"{SIGNAL_EMOJI[signal]} {label} {prefix}{price_fmt} ({arrow}{abs(pct):.2f}%)"


def _kospi_section():
    quote = _local_get("/api/kospi/quote")
    hist = _local_get("/api/kospi/history")
    closes = [c["close"] for c in hist.get("closes", []) if c.get("close") is not None]
    price, prev_close = quote["price"], quote["prevClose"]
    diff = price - prev_close
    dir_signal = _signal_for_dir(_dir_of(diff), "normal")

    pct = diff / prev_close * 100 if prev_close else 0
    arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "-")

    state = _ma_state(closes)
    if not state:
        line = f"{SIGNAL_EMOJI[dir_signal]} 코스피 {price:,.2f} ({arrow}{abs(pct):.2f}%) 데이터 부족"
        return dir_signal, dir_signal, [line]
    last, ma_list, prev_last, prev_ma_list, have_prev = state
    ma5 = dict(ma_list)["5"]
    ma20 = dict(ma_list)["20"]
    if last >= ma5:
        zone = "5일선 위=2배 베팅"
    elif last > ma20:
        zone = "5일선 아래=현금 베팅"
    else:
        zone = "20일선 아래=저점 현금베팅"
    if last >= ma5:
        worse = have_prev and _rank_index(last, ma_list) > _rank_index(prev_last, prev_ma_list)
        ma5_signal = "yellow" if worse else "green"
    elif have_prev and _rank_index(last, ma_list) < _rank_index(prev_last, prev_ma_list):
        ma5_signal = "yellow"
    else:
        ma5_signal = "red"
    rank_text = _describe_rank_change(last, ma_list, prev_last, prev_ma_list) if have_prev else "데이터 부족"
    rank_chain = _format_rank_chain(last, ma_list, "지수")
    lines = [
        f"{SIGNAL_EMOJI[dir_signal]} 코스피 {price:,.2f} ({arrow}{abs(pct):.2f}%) · {zone}",
        f"{SIGNAL_EMOJI[ma5_signal]} 코스피 순위: {rank_chain} ({rank_text})",
    ]
    return dir_signal, ma5_signal, lines


def _stock_section(code):
    quote = _local_get(f"/api/stock/quote?code={code}")
    hist = _local_get(f"/api/stock/history?code={code}")
    theme = _local_get(f"/api/stock/theme?code={code}")
    try:
        live = _local_get(f"/api/stock/investor-live?code={code}")
    except Exception:
        live = None
    try:
        prog = _local_get(f"/api/stock/program-trade?code={code}")
    except Exception:
        prog = None

    name = quote.get("name") or code
    price, prev_close, open_ = quote["price"], quote["prevClose"], quote.get("open")
    diff = price - prev_close
    dir_ = _dir_of(diff)
    is_bull = open_ is not None and price > open_
    is_bear = open_ is not None and price < open_
    candle_label = "양봉" if is_bull else ("음봉" if is_bear else "보합")
    if dir_ == "up":
        candle_signal = "yellow" if is_bear else "green"
    elif dir_ == "down":
        candle_signal = "yellow" if is_bull else "red"
    else:
        candle_signal = "yellow"
    signals = [(candle_signal, SCORE_WEIGHTS["stock"]["candle"])]

    us_signal, us_line, kr_signal, kr_line = None, None, None, None
    info = theme.get("info") if theme.get("found") else None
    if info and info.get("usProxy"):
        try:
            us_data = _local_get(f"/api/quote?symbol={urllib.parse.quote(info['usProxy']['symbol'], safe='')}&range=1d&interval=2m")
            meta = us_data["chart"]["result"][0]["meta"]
            prev = meta.get("previousClose") or meta.get("chartPreviousClose")
            d = meta["regularMarketPrice"] - prev
            us_signal = _signal_for_dir(_dir_of(d), "normal")
            us_pct = d / prev * 100 if prev else 0
            us_arrow = "▲" if d > 0 else ("▼" if d < 0 else "-")
            us_line = f"{SIGNAL_EMOJI[us_signal]} 전일 미국 동일 산업군({info['usProxy']['name']}) {us_arrow}{abs(us_pct):.2f}%"
        except Exception:
            pass
    if info and info.get("krProxy"):
        try:
            kr_data = _local_get(f"/api/stock/quote?code={info['krProxy']['code']}")
            kr_prev = kr_data["prevClose"]
            d = kr_data["price"] - kr_prev
            kr_signal = _signal_for_dir(_dir_of(d), "normal")
            kr_pct = d / kr_prev * 100 if kr_prev else 0
            kr_arrow = "▲" if d > 0 else ("▼" if d < 0 else "-")
            kr_line = f"{SIGNAL_EMOJI[kr_signal]} 국내 동일 산업군({info['krProxy']['name']}) {kr_arrow}{abs(kr_pct):.2f}%"
        except Exception:
            pass
    if us_signal:
        signals.append((us_signal, SCORE_WEIGHTS["stock"]["usSector"]))
    if kr_signal:
        signals.append((kr_signal, SCORE_WEIGHTS["stock"]["krSector"]))

    closes = [c["close"] for c in hist.get("closes", []) if c.get("close") is not None]
    state = _ma_state(closes)
    chart_signal, rank_text = None, "데이터 부족"
    if state:
        last, ma_list, prev_last, prev_ma_list, have_prev = state
        ma5 = dict(ma_list)["5"]
        if last >= ma5:
            worse = have_prev and _rank_index(last, ma_list) > _rank_index(prev_last, prev_ma_list)
            chart_signal = "yellow" if worse else "green"
        elif have_prev and _rank_index(last, ma_list) < _rank_index(prev_last, prev_ma_list):
            chart_signal = "yellow"
        else:
            chart_signal = "red"
        if have_prev:
            rank_text = _describe_rank_change(last, ma_list, prev_last, prev_ma_list)
        rank_chain = _format_rank_chain(last, ma_list, name)
        signals.append((chart_signal, SCORE_WEIGHTS["stock"]["chart"]))

    pct = diff / prev_close * 100 if prev_close else 0
    arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "-")
    lines = [f"{SIGNAL_EMOJI[candle_signal]} {name} ₩{price:,.0f} ({arrow}{abs(pct):.2f}%, {candle_label})"]
    if us_line:
        lines.append(us_line)
    if kr_line:
        lines.append(kr_line)
    if chart_signal:
        lines.append(f"{SIGNAL_EMOJI[chart_signal]} 이평선 순위: {rank_chain} ({rank_text})")

    if live and not live.get("error"):
        fb, ib = live.get("foreignQty", 0) > 0, live.get("institutionQty", 0) > 0
        live_signal = "green" if fb and ib else ("red" if not fb and not ib else "yellow")
        signals.append((live_signal, SCORE_WEIGHTS["stock"]["liveFlow"]))
        lines.append(
            f"{SIGNAL_EMOJI[live_signal]} 수급: 외국인 {fmt_eok(live.get('foreignQty', 0) * price)} · "
            f"기관 {fmt_eok(live.get('institutionQty', 0) * price)}"
        )

    if prog and not prog.get("error"):
        amt = prog.get("netAmount", 0)
        prog_signal = "green" if amt > 0 else ("red" if amt < 0 else "yellow")
        signals.append((prog_signal, SCORE_WEIGHTS["stock"]["program"]))
        lines.append(f"{SIGNAL_EMOJI[prog_signal]} 프로그램매매: {fmt_eok(amt)}")

    score_pct = _weighted_pct(signals)
    return score_pct, name, lines


def fmt_eok(won):
    return f"{'+' if won >= 0 else ''}{round(won / 1e8):,}억"


def fmt_eok_abs(won):
    return f"{round(won / 1e8):,}억"


def _market_breadth_lines():
    try:
        data = _local_get("/api/market/breadth")
        k, q = data["kospi"], data["kosdaq"]
    except Exception:
        return ["등락 종목수 데이터 없음"]

    def fmt(name, b):
        # 폰 한 줄(한글 22자 안팎)에 들어가게: 상승 🔺 / 하락 ⬇️ (한국 관례 색: 빨강 상승, 파랑 하락)
        return f"{name} 🔺{b['up']} ⬇️{b['down']} (보합{b['flat']})"

    return [fmt("코스피", k), fmt("코스닥", q)]


def _volume_rank_lines():
    try:
        rows = _local_get("/api/market/volume-rank").get("rows") or []
    except Exception:
        rows = []
    if not rows:
        return ["📊 거래대금 순위 데이터 없음"]
    lines = ["📊 거래대금 순위 TOP10"]
    for r in rows:
        arrow = "▲" if r.get("dir") == "up" else ("▼" if r.get("dir") == "down" else "-")
        pct = abs(r.get("changePct", 0))
        lines.append(f"{r['rank']}. {r['name']} {fmt_eok_abs(r['tradingValue'])} ({arrow}{pct:.2f}%)")
    lines.append(_dual_buy_hit_line(rows))
    return lines


def _dual_buy_hit_line(rank_rows):
    """TOP10 중 당일 상승 + 외국인·기관·프로그램 순매수가 모두 +인 종목 한 줄(웹 "조건 충족만 보기"와 같은 기준)."""
    try:
        flows = _fetch_volume_rank_flows()["flows"]
    except Exception:
        return "🎯 양매수·프로그램 수급 히트: 확인 실패"
    if not any(f.get("known") for f in flows.values()):
        return "🎯 양매수·프로그램 수급 히트: 수급 데이터 없음"
    hits = [f"{r['name']} +{abs(r.get('changePct', 0)):.2f}%" for r in rank_rows if flows.get(r["code"], {}).get("pass")]
    return "🎯 양매수·프로그램 수급 히트: " + (", ".join(hits) if hits else "없음")


_scores_cache = {"ts": 0, "val": None}
_scores_cache_lock = threading.Lock()


def _compute_scores():
    """60초 캐시 - 같은 시각에 정시 요약과 점수 기록이 같이 계산해도 외부 호출이 두 배가 되지 않게."""
    with _scores_cache_lock:
        if _scores_cache["val"] is not None and time.time() - _scores_cache["ts"] < 60:
            return _scores_cache["val"]
        val = _compute_scores_uncached()
        _scores_cache["val"], _scores_cache["ts"] = val, time.time()
        return val


def _kospi_flow_line():
    """당일 코스피 수급(KRX+NXT 통합 누적 순매수, 키움 당일추이와 같은 값)의 신호등.
    외국인·기관 둘 다 순매수 = 초록, 외국인만 = 노랑, 기관만 = 주황(노랑보다 낮게), 둘 다 순매도(개인이 받아냄) = 빨강."""
    last = _build_flow_trend()["points"][-1]
    foreign, inst, indiv = last["foreign"], last["institution"], last["individual"]
    if foreign > 0 and inst > 0:
        sig = "green"
    elif foreign > 0:
        sig = "yellow"
    elif inst > 0:
        sig = "orange"
    else:
        sig = "red"
    f = lambda v: f"{'+' if v > 0 else ''}{round(v):,}억"
    return sig, f"{SIGNAL_EMOJI[sig]} 코스피 수급: 외국인 {f(foreign)} · 기관 {f(inst)} · 개인 {f(indiv)}"


def _compute_scores_uncached():
    macro_signals = []
    macro_lines = []
    for key, label, symbol, sentiment, prefix, decimals in [
        ("tnx", "미국채10Y", "^TNX", "inverse", "", 3),
        ("wti", "WTI", "CL=F", "inverse", "$", 2),
        ("ndq", "나스닥100선물", "NQ=F", "normal", "$", 0),
        ("btc", "비트코인", "BTC-USD", "normal", "$", 0),
    ]:
        try:
            sig, line = _macro_instrument_line(label, symbol, sentiment, prefix, decimals)
            macro_signals.append((sig, SCORE_WEIGHTS["macro"][key]))
            macro_lines.append(line)
        except Exception:
            macro_lines.append(f"⚪ {label} 데이터 없음")

    try:
        dir_sig, ma5_sig, kospi_lines = _kospi_section()
        macro_signals.extend([(dir_sig, SCORE_WEIGHTS["macro"]["kospiDir"]), (ma5_sig, SCORE_WEIGHTS["macro"]["kospiMa5"])])
        macro_lines.extend(kospi_lines)
    except Exception as e:
        macro_lines.append(f"⚪ 코스피 데이터 없음 ({e})")

    try:
        flow_sig, flow_line = _kospi_flow_line()
        macro_signals.append((flow_sig, SCORE_WEIGHTS["macro"]["kospiFlow"]))
        macro_lines.append(flow_line)
    except Exception:
        macro_lines.append("⚪ 코스피 수급 데이터 없음")

    macro_lines.extend(_market_breadth_lines())

    macro_pct = _weighted_pct(macro_signals) or 0

    try:
        stock_pct, stock_name, stock_lines = _stock_section(TELEGRAM_SUMMARY_STOCK_CODE)
    except Exception as e:
        stock_pct, stock_name, stock_lines = None, TELEGRAM_SUMMARY_STOCK_CODE, [f"⚪ 종목 체크 데이터 없음 ({e})"]

    return macro_pct, macro_lines, stock_pct, stock_name, stock_lines


_SIGNAL_LETTER = {"🟢": "G", "🟡": "Y", "🟠": "O", "🔴": "R", "⚪": "N"}


_MACRO_KEYS = (("tnx", "미국채10Y"), ("wti", "WTI"), ("ndq", "나스닥100선물"), ("btc", "비트코인"),
               ("kospiMa", "코스피 순위"), ("kospiFlow", "코스피 수급"), ("kospiDir", "코스피 "))
_STOCK_KEYS = (("usSector", "미국 동일"), ("krSector", "국내 동일"), ("ma", "이평선 순위"),
               ("flow", "수급:"), ("program", "프로그램매매"))


def _signal_map(lines, keys, fallback_key=None):
    """신호 이모지(🟢🟡🔴⚪)로 시작하는 줄을 키별 G/Y/R/N 문자열("tnx:R wti:G ...")로.
    섹터 ETF처럼 없는 항목이 있어도 위치가 밀리지 않도록 키를 붙인다."""
    out = {}
    for l in lines:
        if not l or l[0] not in _SIGNAL_LETTER:
            continue
        key = next((k for k, s in keys if s in l), fallback_key)
        if key and key not in out:
            out[key] = _SIGNAL_LETTER[l[0]]
    return " ".join(f"{k}:{v}" for k, v in out.items())


# --- 일지 시트용 하루 스냅샷 (/api/ops/snapshot) ---
# 구글 시트의 Apps Script가 장 마감 후(15:30 이후) 이 주소를 불러 `스냅샷` 탭에 하루 한 줄을 쌓는다(sheets/snapshot.gs).
# 서버는 JSON만 내려주고 저장하지 않는다(이력은 시트가 가진다). 항목별로 따로 감싸서 하나가 실패해도 나머지는 준다.
# 종베 점수 종목은 TELEGRAM_SUMMARY_STOCK_CODE 고정(사용자 선택: 방식 B).
def market_snapshot():
    now = _kst_now()
    mins = now.hour * 60 + now.minute
    out = {
        "date": now.strftime("%Y-%m-%d"),
        "dayKey": f"{now.strftime('%y.%m.%d')}({'월화수목금토일'[now.weekday()]})",   # 일지 날짜 칸과 같은 모양
        "asOf": now.strftime("%H:%M"),
        "afterClose": mins >= 15 * 60 + 30,
        "errors": {},
    }

    def part(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out["errors"][name] = str(e)[:100]

    def scores():
        macro, _ml, stock, stock_name, _sl = _compute_scores()
        return {"macro": macro, "stock": stock, "stockName": stock_name, "stockCode": TELEGRAM_SUMMARY_STOCK_CODE}

    def indices():
        res = {}
        for name in ("KOSPI", "KOSDAQ"):
            closes = _fetch_index_closes(name, 400)
            dates = sorted(closes)
            vals = [closes[x] for x in dates]
            d = regime.detail(vals)
            if d:
                d["sinceDate"] = dates[d.pop("sinceIndex")]
                d["lastDate"] = dates[-1]
                d["chgPct"] = round((vals[-1] / vals[-2] - 1) * 100, 2) if len(vals) >= 2 else None   # 전일 종가 대비 등락률(%)
            res[name.lower()] = d
        return res

    def mdd():
        m = mdd_data()
        res = {}
        for mk in ("kospi", "kosdaq"):
            res[mk] = {k: {f: m[mk][k].get(f) for f in ("now", "mdd", "mddDate", "peakDate", "lastDate")} for k in ("index", "credit")}
        return res

    def flow():
        d, err = down20_data()
        if d is None:
            raise ValueError(err)
        return {"ratio": d["ratio"], "below": d["below"], "total": d["total"]}

    def trading():
        t = _fetch_market_trading_value()
        return {mk: round(t[mk][0]["value"] / 1e12, 2) for mk in ("kospi", "kosdaq") if t.get(mk)}

    def align():
        a, err = align_data()
        if a is None:
            raise ValueError(err)
        secs = [r for r in (a.get("sectors") or []) if r["aligned"] >= 2 and r["total"] >= 5]
        by_ratio = sorted(secs, key=lambda r: -r["ratio"])[:3]
        return {"builtAt": a["builtAt"], "finalFor": a.get("finalFor"), "aligned": len(a["items"]), "total": a["total"],
                "topSectors": " · ".join(f"{r['name']} {r['aligned']}/{r['total']}" for r in by_ratio)}

    def volume_rank():
        # 거래대금 TOP20(KRX+NXT 합산, ETF·ETN·관리종목·거래정지 제외, 우선주 포함). 외/기/프는 순매수 부호(+1/-1/0, 모르면 None).
        # 2026-12-01 TOP10→TOP20: 반등 때 11~20위에서 올라오는 종목을 잡으려고. 사이트·텔레 표시는 TOP10 그대로.
        rank = _fetch_volume_rank(20)
        flows = (_fetch_volume_rank_flows(20).get("flows") or {})
        sign = lambda v: None if v is None else (1 if v > 0 else -1 if v < 0 else 0)
        # 평일 15:40 이후엔 가격·등락률을 KRX 정규장 종가(15:30)로 고정 — 시간외 단일가로 움직이는 값 대신. 실패하면 순위 응답 값.
        kst = datetime.now(timezone.utc) + timedelta(hours=9)
        closes = {}
        # 업종(네이버 세분 업종, 정배열 목록과 같은 맵 — 우선주는 보통주 코드로 찾음)·거래대금 배수. 실패해도 순위는 그대로 준다.
        try:
            sector_map = _align_sector_map()
        except Exception as e:
            sector_map = {}
            out["errors"]["volumeRankSector"] = str(e)[:100]
        def tv_ratio(r):
            try:
                return r["code"], _naver_tv_ratio(r["code"], kst.strftime("%Y%m%d"))
            except Exception:
                return r["code"], None
        with ThreadPoolExecutor(max_workers=5) as ex:
            ratios = dict(ex.map(tv_ratio, rank))
        if kst.weekday() < 5 and kst.hour * 60 + kst.minute >= 15 * 60 + 40 and rank:
            date = kst.strftime("%Y%m%d")
            def one(r):
                try:
                    return r["code"], _krx_regular_close(r["code"], date)
                except Exception:
                    return r["code"], None
            with ThreadPoolExecutor(max_workers=5) as ex:
                closes = dict(ex.map(one, rank))
        rows = []
        for r in rank:
            f = flows.get(r["code"]) or {}
            price, pct = r["price"], r["changePct"]
            c = closes.get(r["code"])
            if c:
                price, pct = c[0], (c[0] / c[1] - 1) * 100
            rows.append({"rank": r["rank"], "code": r["code"], "name": r["name"], "price": price,
                         "changePct": round(pct, 2), "tradingValueEok": round(r["tradingValue"] / 1e8),
                         "foreign": sign(f.get("foreignQty")), "institution": sign(f.get("institutionQty")),
                         "program": sign(f.get("programNetAmount")), "hit": bool(f.get("pass")),
                         "sector": sector_map.get(r["code"]) or sector_map.get(r["code"][:5] + "0") or "",
                         "tvRatio": ratios.get(r["code"])})
        return rows

    for name, fn in (("scores", scores), ("indices", indices), ("mdd", mdd), ("down20", flow), ("trading", trading), ("align", align),
                     ("volumeRank", volume_rank)):
        part(name, fn)
    return out


def build_score_snapshot(slot):
    """점수 기록 한 줄. macro_sig 키: tnx wti ndq btc kospiDir kospiMa. stock_sig 키: candle usSector
    krSector ma flow program (없는 항목은 생략)."""
    now = datetime.now(timezone.utc) + timedelta(hours=9)
    macro_pct, macro_lines, stock_pct, stock_name, stock_lines = _compute_scores()
    return {
        "date": now.strftime("%Y-%m-%d"),
        "slot": slot if slot in ("close", "extended") else "manual",
        "time": now.strftime("%H:%M"),
        "macro": macro_pct,
        "stock": stock_pct,
        "stock_code": TELEGRAM_SUMMARY_STOCK_CODE,
        "stock_name": stock_name,
        "macro_sig": _signal_map(macro_lines, _MACRO_KEYS),
        "stock_sig": _signal_map(stock_lines, _STOCK_KEYS, "candle"),
    }


def _compact_summary_lines(macro_lines, stock_lines):
    """정시 요약만 폰 화면(한 줄≈한글 22자)에 맞게 다듬는다. 점수 기록(_signal_map)은 원본 줄을 쓰므로 영향 없음.
    - 순위 체인의 "일선" 생략, 코스피 순위 줄의 괄호 설명 생략(상단 "📢 코스피 변화"와 중복)
    - 코스피 지수 줄의 구간 문구(20일선 아래=저점 현금베팅 등) 생략
    - 코스피 수급은 "수급(억) 외국인 -4,628 · …", 동일 산업군은 미국/국내 각각 한 줄(ETF 이름 생략)"""
    def trim(line):
        line = re.sub(r"(순위: )([^(]+)", lambda m: m.group(1) + re.sub(r"(\d+)일선", r"\1", m.group(2)), line)
        if "코스피 순위:" in line:
            line = re.sub(r"\s*\(.*\)\s*$", "", line)
        elif "코스피 수급:" in line:
            line = re.sub(r"(\d)억", r"\1", line.replace("코스피 수급: ", "수급(억) "))
        elif " · " in line and "코스피 " in line:
            line = re.sub(r" · \d+일선 (위|아래)=.*$", "", line)
        line = re.sub(r"전일 미국 동일 산업군\(.*?\)", "미국 동일산업군(전일)", line)
        line = re.sub(r"국내 동일 산업군\(.*?\)", "국내 동일산업군", line)
        return line

    return [trim(l) for l in macro_lines], [trim(l) for l in stock_lines]


def _jongbae_regime_lines():
    """15:10 요약에 붙는 종베 직전 블록(예전 15:00 알림): 신호등 + 장세 한 줄. 장세가 바뀐 날만 규칙 문구까지."""
    out = []
    try:
        state = jongbae_state()
        if state:
            out.append(f"🚦 종베 신호등 {state['emoji']} {state['label']}")
    except Exception:
        pass
    try:
        info = compute_regime(include_today=True)
        r = info["regime"]
        out.append(f"{REGIME_EMOJI[r]} {REGIME_LABEL[r]} · 60일 고점 대비 {info['drawdown']:+.1f}%")
        if info["changed"]:
            out.append(f"🔔 장세 전환: {REGIME_LABEL[info['prev']]} → {REGIME_LABEL[r]}")
            out.append("")
            out.extend(_rules_lines(r))
    except Exception:
        pass
    return out


def _score_delta(now_pct, base_pct):
    if now_pct is None or base_pct is None:
        return ""
    d = now_pct - base_pct
    return f" (15:10 대비 {d:+d}%p)" if d else " (15:10과 같음)"


def build_short_summary_text(now, macro_pct, stock_pct, stock_name, macro_lines, stock_lines):
    """19:40 짧은 요약: 점수(15:10 대비 변화) + 코스피·종목 가격 한 줄씩."""
    base = _score_snap.get((now.strftime("%Y-%m-%d"), "close")) or {}
    lines = [f"🌙 마감 요약 · {now.strftime('%m/%d %H:%M')}",
             f"매크로 체크 {macro_pct}%" + _score_delta(macro_pct, base.get("macro"))]
    if stock_pct is not None:
        lines.append(f"종목체크({stock_name}) {stock_pct}%" + _score_delta(stock_pct, base.get("stock")))
    kospi = next((l for l in macro_lines if "코스피 " in l and "순위" not in l and "수급" not in l and "🔺" not in l), None)
    if kospi:
        lines.append(kospi)
    if stock_lines:
        lines.append(stock_lines[0])
    return "\n".join(lines)


def build_dashboard_summary_text():
    now = datetime.now(timezone.utc) + timedelta(hours=9)
    if now.hour == 19:
        macro_pct, macro_lines, stock_pct, stock_name, stock_lines = _compute_scores()
        macro_lines, stock_lines = _compact_summary_lines(macro_lines, stock_lines)
        return build_short_summary_text(now, macro_pct, stock_pct, stock_name, macro_lines, stock_lines)
    macro_pct, macro_lines, stock_pct, stock_name, stock_lines = _compute_scores()

    macro_fire, stock_fire, fire_banner = _fire_tier(macro_pct, stock_pct)

    header = f"📊 종가베팅 체크리스트 · {now.strftime('%m/%d %H:%M')}"

    summary_lines = [f"매크로 체크 {macro_pct}%" + (" " + "🔥" * macro_fire if macro_fire else "")]
    if stock_pct is not None:
        summary_lines.append(f"종목체크({stock_name}) {stock_pct}%" + (" " + "🔥" * stock_fire if stock_fire else ""))
    else:
        summary_lines.append("종목 체크 데이터 없음")
    summary_lines.extend(_kospi_change_headline())
    if fire_banner:
        summary_lines.append(fire_banner)
    if now.hour == 15:
        jb = _jongbae_regime_lines()
        if jb:
            summary_lines.append("")
            summary_lines.extend(jb)

    # 거래대금 순위는 KIS 호출이 두 번(KRX+NXT) 더 들어가는 무거운 섹션이라,
    # 하루 중 장 시작(09:10)과 마감 전(15:10) 체크포인트에만 같이 보낸다.
    macro_lines, stock_lines = _compact_summary_lines(macro_lines, stock_lines)
    blocks = [macro_lines, stock_lines]
    if now.hour in (9, 15):
        blocks.append(_volume_rank_lines())

    parts = [header, *summary_lines]
    for block in blocks:
        parts.append("")
        parts.extend(block)
    parts.append("")
    parts.append("----")
    return "\n".join(parts)


def send_telegram_message(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    body = json.dumps({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        result = json.loads(resp.read())
    if not result.get("ok"):
        raise ValueError(result.get("description", "telegram send failed"))


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    _rsi_cache_load()
    # 120분봉 RSI 규칙 알림은 사용자 요청으로 중단(2026-10-13): 키움 차트와 신호가 안 맞는다고 판단.
    # threading.Thread(target=_rsi_scheduler, daemon=True).start()   # ← 다시 켜려면 주석 해제
    threading.Thread(target=_summary_scheduler, daemon=True).start()
    threading.Thread(target=_alert_scheduler, daemon=True).start()
    threading.Thread(target=_nbreak_scheduler, daemon=True).start()
    threading.Thread(target=_regime_scheduler, daemon=True).start()
    threading.Thread(target=_breadth_scheduler, daemon=True).start()
    threading.Thread(target=_align_scheduler, daemon=True).start()
    threading.Thread(target=_fred_prewarm_loop, daemon=True).start()
    with Server((HOST, PORT), Handler) as httpd:
        print(f"Serving dashboard on http://{HOST}:{PORT}")
        httpd.serve_forever()

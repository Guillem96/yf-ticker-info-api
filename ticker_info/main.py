import concurrent.futures
import datetime
import enum
from itertools import repeat
import logging
import math
from typing import Literal, Optional, Union

from curl_cffi.requests.exceptions import HTTPError
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import Request
from fastapi.responses import JSONResponse
import pandas as pd
import pydantic
import pydantic_settings
import yfinance as yf  # type: ignore

from ticker_info import utils


class Settings(pydantic_settings.BaseSettings):
    cache_dir: str = ".cache"
    cache_disabled: bool = False
    cache_ttl: int = 3600
    log_level: str = "DEBUG"
    max_workers: int = 5


class PriceRange(pydantic.BaseModel):
    high: float
    low: float


class HistoricalEntry(pydantic.BaseModel):
    date: datetime.date
    price: float


SupportedCurrency = Literal[
    "EUR", "USD", "GBp", "GBP", "CHF", "SEK", "DKK", "NOK", "PLN"
]


class TickerInfo(pydantic.BaseModel):
    price: float
    change_rate: float
    name: str
    ticker: str
    yearly_dividend_yield: Optional[float]
    next_dividend_yield: float
    yearly_dividend_value: Optional[float]
    next_dividend_value: Optional[float]
    website: Optional[str]
    currency: Union[SupportedCurrency, str]
    ex_dividend_date: Optional[datetime.date]
    dividend_payment_date: Optional[datetime.date]
    earning_dates: list[datetime.date]
    sector: str
    country: str
    industry: str
    is_etf: bool
    monthly_price_range: PriceRange
    yearly_price_range: PriceRange
    historical_data: list[HistoricalEntry] = pydantic.Field(default_factory=list)


class TickerNotFoundError(Exception):
    def __init__(self, ticker: str) -> None:
        super().__init__(f"{ticker} not found")


app = FastAPI()
settings = Settings()

# Logging Setup (guard against duplicate handlers on hot reload)
logger = logging.getLogger(__name__)
logger.setLevel(settings.log_level)
if not logger.handlers:
    ch = logging.StreamHandler()
    ch.setLevel(settings.log_level)
    formatter = logging.Formatter(
        "[%(filename)s:%(lineno)d | %(levelname)s] %(message)s"
    )
    ch.setFormatter(formatter)
    logger.addHandler(ch)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class HistoryResample(str, enum.Enum):
    month = "month"
    year = "year"
    day = "day"


@app.exception_handler(TickerNotFoundError)
async def ticker_not_found_err_handler(
    _: Request,
    exc: TickerNotFoundError,
) -> JSONResponse:
    return JSONResponse({"message": str(exc)}, status_code=404)


@app.get("/{ticker}/history")
def get_ticker_history(
    ticker: str,
    start: datetime.datetime,
    end: datetime.datetime,
) -> list[float]:
    yf_ticker = yf.Ticker(ticker)
    hist = yf_ticker.history(start=start, end=end)
    if hist is None or hist.empty or "Close" not in hist:
        raise TickerNotFoundError(ticker)
    return [float(v) for v in hist["Close"].dropna().tolist()]


@app.get("/{ticker}")
def get_ticker_info(
    ticker: str,
    history_resample: Optional[HistoryResample] = None,
    history_start: Optional[datetime.datetime] = None,
    history_end: Optional[datetime.datetime] = None,
) -> Union[TickerInfo, list[TickerInfo]]:
    logger.info(f"Requesting tickers: {ticker}")
    logger.info(f"History: {history_resample} {history_start} {history_end}")

    # Validate raw query parameters BEFORE assigning a default history_end
    provided_flags = (
        history_resample is not None,
        history_start is not None,
        history_end is not None,
    )
    if any(provided_flags) and not (
        history_resample is not None and history_start is not None
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "When requesting historical data, both history_resample and "
                "history_start must be provided (history_end defaults to now if omitted)."
            ),
        )

    if history_resample is not None and history_start is not None:
        history_end = history_end or datetime.datetime.now()

    if "," in ticker:
        raw_tickers = [t.strip() for t in ticker.split(",") if t.strip()]
        if not raw_tickers:
            raise HTTPException(status_code=400, detail="No valid tickers provided")

        it = zip(
            raw_tickers,
            repeat(history_resample),
            repeat(history_start),
            repeat(history_end),
        )
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=settings.max_workers
        ) as executor:
            results = list(executor.map(lambda args: _get_ticker_info(*args), it))
            logger.debug(results)
            return results

    return _get_ticker_info(
        ticker.strip(), history_resample, history_start, history_end
    )


def _clean_float(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f_val = float(val)
    if math.isnan(f_val) or math.isinf(f_val):
        return None
    return f_val


def _normalize_tz_naive(df: pd.DataFrame) -> pd.DataFrame:
    """Strip timezone info while preserving the exchange-local wall date."""
    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex) and out.index.tz is not None:
        out.index = out.index.tz_localize(None)
    return out


def _normalize_div_to_major(
    div_val: Optional[float], currency: str, price_major: float
) -> Optional[float]:
    """
    On LSE ('GBp'), stock prices are quoted in pence (e.g. 2500.0 = £25.00),
    while Yahoo's dividend fields and chart Dividends series can be reported in
    either GBP (e.g. 0.85) or GBp (e.g. 85.0) depending on the endpoint/ticker.
    Heuristic: if currency is GBp and a dividend implies >50% yield in GBP, it is in pence.
    """
    val = _clean_float(div_val)
    if val is None:
        return None
    if currency == "GBp" and price_major > 0 and (val / price_major) > 0.5:
        return val / 100.0
    return val


@utils.cache_to_file(
    base_dir=settings.cache_dir,
    ttl=settings.cache_ttl,
    disable=settings.cache_disabled,
)
def _get_ticker_info(
    ticker: str,
    history_resample: Optional[HistoryResample] = None,
    history_start: Optional[datetime.datetime] = None,
    history_end: Optional[datetime.datetime] = None,
) -> TickerInfo:
    yf_ticker = yf.Ticker(ticker)
    try:
        info = yf_ticker.get_info()
    except (AttributeError, HTTPError) as exc:
        logger.error(f"HTTP/Attribute error from yfinance for {ticker}: {exc}")
        raise TickerNotFoundError(ticker) from exc

    if not info or info == {"trailingPegRatio": None}:
        logger.error(f"Retrieved invalid/empty info for {ticker}")
        raise TickerNotFoundError(ticker)

    price = _clean_float(
        info.get("currentPrice")
        or info.get("regularMarketPrice")
        or info.get("navPrice")
    )
    if price is None:
        try:
            price = _clean_float(yf_ticker.fast_info.last_price)
        except Exception:
            price = None

    prev_close = _clean_float(
        info.get("previousClose") or info.get("regularMarketPreviousClose")
    )
    if price is None or not prev_close:
        logger.error(f"Missing price or previousClose for {ticker}")
        raise TickerNotFoundError(ticker)

    change_rate = (price - prev_close) / prev_close * 100.0

    try:
        raw_cal = yf_ticker.get_calendar()
        calendar: dict = raw_cal if isinstance(raw_cal, dict) else {}
    except (AttributeError, HTTPError, TypeError):
        calendar = {}

    # Fetch history ONCE covering at least 380 days (for 1y price range + 375d EU dividend window)
    # and extending earlier/later if history_start / history_end require it.
    now_naive = datetime.datetime.now()
    min_required_start = now_naive - datetime.timedelta(days=380)

    req_start = (
        history_start.replace(tzinfo=None)
        if (history_start is not None and history_start.tzinfo is not None)
        else history_start
    )
    req_end = (
        history_end.replace(tzinfo=None)
        if (history_end is not None and history_end.tzinfo is not None)
        else history_end
    )

    fetch_start = (
        min(min_required_start, req_start)
        if req_start is not None
        else min_required_start
    )
    fetch_end = max(now_naive, req_end) if req_end is not None else now_naive

    raw_history = yf_ticker.history(
        start=fetch_start, end=fetch_end, actions=True
    )
    history_df = (
        _normalize_tz_naive(raw_history)
        if (raw_history is not None and not raw_history.empty)
        else pd.DataFrame()
    )

    yearly_price_range, monthly_price_range = _get_price_range(
        history_df, now_naive, fallback_price=price, info=info
    )

    div_metrics = _extract_dividend_metrics(
        history_df=history_df,
        yf_ticker=yf_ticker,
        info=info,
        calendar=calendar,
        price=price,
    )

    is_etf = info.get("quoteType") == "ETF"
    earning_dates = (
        [] if is_etf else _get_earning_dates(yf_ticker, calendar=calendar)
    )

    if (
        history_resample is not None
        and req_start is not None
        and req_end is not None
    ):
        historical_data = _get_historical_data(
            history_df, history_resample, req_start, req_end
        )
    else:
        historical_data = []

    return TickerInfo(
        name=info.get("shortName") or info.get("longName") or ticker,
        ticker=ticker,
        price=price,
        change_rate=change_rate,
        yearly_dividend_yield=div_metrics["yearly_dividend_yield"],
        yearly_dividend_value=div_metrics["yearly_dividend_value"],
        next_dividend_value=div_metrics["next_dividend_value"],
        next_dividend_yield=div_metrics["next_dividend_yield"],
        currency=info.get("currency") or "USD",
        sector=info.get("sectorDisp") or info.get("sector") or "",
        earning_dates=earning_dates,
        website=info.get("website"),
        country=info.get("country") or "",
        industry=info.get("industryDisp") or info.get("industry") or "",
        is_etf=is_etf,
        ex_dividend_date=div_metrics["ex_dividend_date"],
        dividend_payment_date=div_metrics["dividend_payment_date"],
        monthly_price_range=monthly_price_range,
        yearly_price_range=yearly_price_range,
        historical_data=historical_data,
    )


def _extract_dividend_metrics(
    history_df: pd.DataFrame,
    yf_ticker: yf.Ticker,
    info: dict,
    calendar: dict,
    price: float,
) -> dict:
    currency = info.get("currency") or "USD"
    price_major = price / 100.0 if currency == "GBp" else price

    # 1. Extract dividend events from the already-fetched history DataFrame (actions=True)
    div_series = pd.Series(dtype=float)
    if not history_df.empty and "Dividends" in history_df.columns:
        non_zero = history_df["Dividends"][history_df["Dividends"] > 0]
        if not non_zero.empty:
            div_series = non_zero

    # Fallback to full ticker.dividends if history slice had no payments (e.g. older ex-div date)
    if div_series.empty:
        try:
            raw_divs = yf_ticker.dividends
            if raw_divs is not None and not raw_divs.empty:
                div_copy = raw_divs[raw_divs > 0].copy()
                if isinstance(div_copy.index, pd.DatetimeIndex) and div_copy.index.tz is not None:
                    div_copy.index = div_copy.index.tz_localize(None)
                div_series = div_copy
        except Exception as exc:
            logger.debug(f"Could not fetch fallback dividends series: {exc}")

    ttm_div_major: Optional[float] = None
    last_div_major: Optional[float] = None
    last_ex_date_series: Optional[datetime.date] = None

    if not div_series.empty:
        # 375-day window prevents annual European payers from dropping to 0 on slight calendar drift
        cutoff = datetime.datetime.now() - datetime.timedelta(days=375)
        ttm_slice = div_series[div_series.index >= cutoff]
        if not ttm_slice.empty:
            raw_ttm = float(ttm_slice.sum())
            ttm_div_major = _normalize_div_to_major(raw_ttm, currency, price_major)

        raw_last = float(div_series.iloc[-1])
        last_div_major = _normalize_div_to_major(raw_last, currency, price_major)
        last_ex_date_series = div_series.index[-1].date()

    # 2. Resolve single-payment (last/next proxy) and annual dividend amounts in major currency units
    info_last_div = _normalize_div_to_major(
        info.get("lastDividendValue"), currency, price_major
    )
    last_div = info_last_div if info_last_div is not None else last_div_major

    info_yearly_div = _normalize_div_to_major(
        info.get("dividendRate") or info.get("trailingAnnualDividendRate"),
        currency,
        price_major,
    )
    yearly_div = (
        info_yearly_div if info_yearly_div is not None else ttm_div_major
    )

    # 3. Resolve yields consistently as decimal ratios (e.g. 0.042 for 4.2%)
    raw_yield = _clean_float(
        info.get("dividendYield")
        if info.get("dividendYield") is not None
        else info.get("trailingAnnualDividendYield")
    )
    if raw_yield is not None:
        # Guard against yfinance versions returning percentage (4.2) vs ratio (0.042)
        yearly_yield: Optional[float] = (
            round(raw_yield / 100.0, 4) if raw_yield > 1.0 else round(raw_yield, 4)
        )
    elif yearly_div is not None and price_major > 0:
        yearly_yield = round(yearly_div / price_major, 4)
    else:
        yearly_yield = None

    if yearly_div is None and yearly_yield is not None and price_major > 0:
        yearly_div = round(yearly_yield * price_major, 3)
    elif yearly_div is not None:
        yearly_div = round(yearly_div, 3)

    if last_div is not None:
        last_div = round(last_div, 3)

    next_yield = (
        round(last_div / price_major, 4)
        if (last_div is not None and price_major > 0)
        else 0.0
    )

    # 4. Timezone-safe Ex-Dividend Date & Payment Date
    ex_date: Optional[datetime.date] = None
    ex_ts = info.get("exDividendDate")
    if isinstance(ex_ts, (int, float)):
        ex_date = datetime.datetime.fromtimestamp(
            ex_ts, tz=datetime.timezone.utc
        ).date()
    else:
        cal_ex = calendar.get("Ex-Dividend Date")
        if isinstance(cal_ex, list) and cal_ex:
            cal_ex = cal_ex[0]
        if isinstance(cal_ex, datetime.datetime):
            ex_date = cal_ex.date()
        elif isinstance(cal_ex, datetime.date):
            ex_date = cal_ex
        else:
            ex_date = last_ex_date_series

    payment_date: Optional[datetime.date] = None
    raw_pay = calendar.get("Dividend Date")
    if isinstance(raw_pay, list) and raw_pay:
        raw_pay = raw_pay[0]
    if isinstance(raw_pay, datetime.datetime):
        payment_date = raw_pay.date()
    elif isinstance(raw_pay, datetime.date):
        payment_date = raw_pay

    return {
        "yearly_dividend_yield": yearly_yield,
        "yearly_dividend_value": yearly_div,
        "next_dividend_value": last_div,
        "next_dividend_yield": next_yield,
        "ex_dividend_date": ex_date,
        "dividend_payment_date": payment_date,
    }


def _to_date(val: object) -> Optional[datetime.date]:
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    return None


def _get_earning_dates(
    ticker: yf.Ticker, calendar: Optional[dict] = None
) -> list[datetime.date]:
    dates: set[datetime.date] = set()

    # 1. Primary upcoming earnings window from quoteSummary calendar
    if calendar and "Earnings Date" in calendar:
        cal_dates = calendar["Earnings Date"]
        if isinstance(cal_dates, list):
            for item in cal_dates:
                parsed = _to_date(item)
                if parsed is not None:
                    dates.add(parsed)
        else:
            parsed = _to_date(cal_dates)
            if parsed is not None:
                dates.add(parsed)

    # 2. Historical & extended earnings dates from scraped earnings table
    try:
        df = ticker.get_earnings_dates(limit=12)
        if df is not None and not df.empty and isinstance(df.index, pd.DatetimeIndex):
            # ts.date() preserves the exchange-local date prior to any UTC conversion
            dates.update(ts.date() for ts in df.index)
    except Exception as exc:
        logger.warning(f"Could not fetch earnings dates table for {ticker.ticker}: {exc}")

    return sorted(dates, reverse=True)


def _get_price_range(
    history_df: pd.DataFrame,
    today: datetime.datetime,
    fallback_price: float,
    info: dict,
) -> tuple[PriceRange, PriceRange]:
    one_month_ago = today - datetime.timedelta(days=30)
    one_year_ago = today - datetime.timedelta(days=365)

    if history_df.empty:
        y_high = _clean_float(info.get("fiftyTwoWeekHigh")) or fallback_price
        y_low = _clean_float(info.get("fiftyTwoWeekLow")) or fallback_price
        return (
            PriceRange(high=y_high, low=y_low),
            PriceRange(high=fallback_price, low=fallback_price),
        )

    yearly_data = history_df[
        (history_df.index >= one_year_ago) & (history_df.index <= today)
    ]
    monthly_data = yearly_data[yearly_data.index >= one_month_ago]

    yearly_high = (
        _clean_float(yearly_data["High"].max())
        if not yearly_data.empty
        else None
    ) or _clean_float(info.get("fiftyTwoWeekHigh")) or fallback_price
    yearly_low = (
        _clean_float(yearly_data["Low"].min())
        if not yearly_data.empty
        else None
    ) or _clean_float(info.get("fiftyTwoWeekLow")) or fallback_price

    monthly_high = (
        _clean_float(monthly_data["High"].max())
        if not monthly_data.empty
        else None
    ) or yearly_high
    monthly_low = (
        _clean_float(monthly_data["Low"].min())
        if not monthly_data.empty
        else None
    ) or yearly_low

    return (
        PriceRange(high=yearly_high, low=yearly_low),
        PriceRange(high=monthly_high, low=monthly_low),
    )


def _get_historical_data(
    history_df: pd.DataFrame,
    resample: HistoryResample,
    start: datetime.datetime,
    end: datetime.datetime,
) -> list[HistoricalEntry]:
    if history_df.empty or "Close" not in history_df.columns:
        return []

    sliced = history_df[(history_df.index >= start) & (history_df.index <= end)]
    if sliced.empty:
        return []

    close_series = sliced["Close"].dropna()
    if close_series.empty:
        return []

    if resample == HistoryResample.month:
        resampled = close_series.resample("MS").first().ffill().dropna()
    elif resample == HistoryResample.year:
        resampled = close_series.resample("YS").first().ffill().dropna()
    elif resample == HistoryResample.day:
        resampled = close_series
    else:
        raise ValueError(f"Unsupported resample value: {resample}")

    return [
        HistoricalEntry(date=ts.date(), price=float(val))
        for ts, val in resampled.items()
    ]

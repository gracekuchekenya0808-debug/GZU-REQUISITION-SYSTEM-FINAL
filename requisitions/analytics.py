import warnings

import pandas as pd
from statsmodels.tsa.arima.model import ARIMA

MIN_ARIMA_MONTHS = 6


def prepare_monthly_series(time_series):
    series = pd.Series(time_series).copy()
    if series.empty:
        return pd.Series(dtype=float)

    series.index = pd.to_datetime(series.index).to_period('M').to_timestamp()
    series = pd.to_numeric(series, errors='coerce').fillna(0)
    series = series.groupby(level=0).sum().sort_index()

    month_index = pd.date_range(series.index.min(), series.index.max(), freq='MS')
    return series.reindex(month_index, fill_value=0).astype(float)


def fallback_forecast(time_series, steps=3):
    series = prepare_monthly_series(time_series)
    if series.empty:
        start_month = pd.Timestamp.today().to_period('M').to_timestamp()
        forecast_index = pd.date_range(start_month, periods=steps, freq='MS')
        return pd.Series([0] * steps, index=forecast_index, dtype=float)

    forecast_index = pd.date_range(series.index[-1] + pd.DateOffset(months=1), periods=steps, freq='MS')
    non_zero = series[series > 0]
    if non_zero.empty:
        return pd.Series([0] * steps, index=forecast_index, dtype=float)

    recent = series.tail(min(3, len(series)))
    weights = pd.Series(range(1, len(recent) + 1), index=recent.index, dtype=float)
    weighted_recent = float((recent * weights).sum() / weights.sum())
    demand_probability = len(non_zero) / len(series)
    intermittent_baseline = float(non_zero.tail(3).mean() * demand_probability)
    baseline = max(weighted_recent, intermittent_baseline)

    if len(series) >= 2 and series.iloc[-1] < series.iloc[-2]:
        decay = 0.85 if series.iloc[-1] == 0 else 0.9
        values = [baseline * (decay ** step) for step in range(steps)]
    elif len(series) >= 2 and series.iloc[-1] > series.iloc[-2]:
        monthly_growth = min(series.iloc[-1] - series.iloc[-2], baseline * 0.25)
        values = [baseline + (monthly_growth * (step + 1)) for step in range(steps)]
    else:
        values = [baseline] * steps

    values = [max(0, value) for value in values]
    return pd.Series(values, index=forecast_index, dtype=float)


def train_arima_model(time_series, steps=3):
    series = prepare_monthly_series(time_series)
    fallback = fallback_forecast(series, steps=steps)

    if len(series) < MIN_ARIMA_MONTHS or series.nunique(dropna=True) <= 1:
        return None, fallback

    best_fit = None
    best_aic = None
    candidate_orders = [
        (1, 1, 1),
        (1, 1, 0),
        (0, 1, 1),
        (0, 1, 0),
        (1, 0, 1),
        (1, 0, 0),
        (0, 0, 1),
    ]

    for order in candidate_orders:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                model = ARIMA(
                    series,
                    order=order,
                    enforce_stationarity=False,
                    enforce_invertibility=False,
                )
                model_fit = model.fit()
        except Exception:
            continue

        if best_aic is None or model_fit.aic < best_aic:
            best_aic = model_fit.aic
            best_fit = model_fit

    if best_fit is None:
        return None, fallback

    forecast = best_fit.forecast(steps=steps)
    forecast_index = pd.date_range(series.index[-1] + pd.DateOffset(months=1), periods=steps, freq='MS')
    forecast_values = pd.Series(pd.to_numeric(forecast, errors='coerce')).to_numpy()
    forecast = pd.Series(forecast_values, index=forecast_index)
    forecast = forecast.fillna(0).clip(lower=0)
    if forecast.sum() <= 0 and series.sum() > 0 and fallback.sum() > 0:
        return None, fallback

    return best_fit, forecast


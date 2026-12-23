# app/services/satellite.py

import logging
import openmeteo_requests
import requests_cache
from celery.exceptions import SoftTimeLimitExceeded
from retry_requests import retry

logger = logging.getLogger(__name__)

# ── Open-Meteo client (free, no API key) ──────────────────────
# In the system temp folder: it holds farm coordinates, and the app may not be
# allowed to write in its own folder.
cache_session = requests_cache.CachedSession(
    "agri_weather_cache", use_temp=True, expire_after=3600
)
retry_session = retry(cache_session, retries=3, backoff_factor=0.5)
openmeteo = openmeteo_requests.Client(session=retry_session)

def get_weather_for_field(latitude: float, longitude: float) -> dict:
    """
    Fetch current weather + 3-day forecast for a field location.
    Returns a dict with temperature, humidity, rainfall, wind.
    """
    try:
        responses = openmeteo.weather_api(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": [
                    "temperature_2m",
                    "relative_humidity_2m",
                    "precipitation",
                    "wind_speed_10m",
                ],
                "daily": [
                    "precipitation_sum",
                    "temperature_2m_max",
                    "temperature_2m_min",
                ],
                "timezone": "Asia/Karachi",
                "forecast_days": 3,
            }
        )

        response = responses[0]
        current = response.Current()
        daily = response.Daily()

        weather = {
            "temperature_c": round(current.Variables(0).Value(), 1),
            "humidity_pct":  round(current.Variables(1).Value(), 1),
            "precipitation_mm": round(current.Variables(2).Value(), 2),
            "wind_speed_kmh": round(current.Variables(3).Value(), 1),
            "forecast_rain_mm": [
                round(daily.Variables(0).ValuesAsNumpy()[i].item(), 2)
                for i in range(3)
            ],
            "forecast_temp_max": [
                round(daily.Variables(1).ValuesAsNumpy()[i].item(), 1)
                for i in range(3)
            ],
        }

        logger.info("Weather fetched")
        return weather

    except SoftTimeLimitExceeded:
        raise   # the task is out of time, which is not a weather failure
    except Exception as e:
        # Not the text of the error: it has the coordinates.
        logger.error(f"Weather fetch failed: {type(e).__name__}")
        return {}

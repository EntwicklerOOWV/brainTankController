# tests/test_weather_providers.py
from datetime import datetime

import pytest
import requests

from modules import weather_providers
from modules.weather_providers import (
    ITWHProvider,
    MeteoblueProvider,
    OpenMeteo15MinProvider,
    OpenMeteoProvider,
    OpenWeatherMapOneCallProvider,
    _current_interval_key,
    _shift_to_interval_start,
    _to_gmt1,
    get_provider,
)


@pytest.fixture
def fixed_now(monkeypatch):
    """Setzt die "aktuelle" Ortszeit der Provider auf einen festen Wert."""
    def _set(now: datetime) -> None:
        monkeypatch.setattr(weather_providers, "_now_local", lambda: now)
    return _set
# ---------- Fixtures: Beispiel-Responses der APIs ----------


@pytest.fixture
def owm_onecall_response():
    return {
        "current": {"dt": 1717000000, "rain": {"1h": 0.5}},
        "hourly": [
            {"dt": 1717000000, "rain": {"1h": 0.5}},
            {"dt": 1717003600, "rain": {"1h": 0.0}},
            {"dt": 1717007200},  # kein "rain"-Key -> Randfall
        ],
    }


@pytest.fixture
def meteoblue_response():
    return {
        "data_1h": {
            "time": ["2024-06-01 12:00", "2024-06-01 13:00"],
            "precipitation": [0.2, 0.0],
        }
    }


@pytest.fixture
def itwh_response():
    return {
        "vorhersageZeit": "2024-06-01 12:00",
        "aktuell": {"2024-06-01 12:00": 50},   # -> 0.5 mm
        "vorhersage": {
            "2024-06-01 12:05": 100,           # -> 1.0 mm
            "2024-06-01 12:10": 0,
        },
    }


@pytest.fixture
def open_meteo_response():
    return {
        "latitude": 53.14,
        "longitude": 8.17,
        "hourly": {
            "time": ["2024-06-01T00:00", "2024-06-01T01:00", "2024-06-01T02:00"],
            "precipitation": [0.0, 0.5, 1.2],
        },
    }


@pytest.fixture
def open_meteo_15min_response():
    return {
        "latitude": 53.14,
        "longitude": 8.17,
        "minutely_15": {
            "time": ["2024-06-01T12:00", "2024-06-01T12:15",
                     "2024-06-01T12:30", "2024-06-01T12:45"],
            "precipitation": [0.0, 0.3, 1.1, 0.0],
        },
    }

# ---------- OpenWeatherMapProvider ----------


class TestOpenWeatherMapOneCallProvider:
    def test_fetch_normalizes_data(self, requests_mock, owm_onecall_response):
        requests_mock.get(OpenWeatherMapOneCallProvider.BASE_URL,
                          json=owm_onecall_response)

        result = OpenWeatherMapOneCallProvider(
            api_key="dummy").fetch(lat=53.15, lon=8.16)

        assert result["latitude"] == 53.15
        assert result["projected_ppt"] == 0.5
        assert len(result["forecast"]) == 3
        # fehlender "rain"-Key -> 0.0
        assert 0.0 in result["forecast"].values()

    def test_fetch_sends_api_key_and_excludes(self, requests_mock, owm_onecall_response):
        requests_mock.get(OpenWeatherMapOneCallProvider.BASE_URL,
                          json=owm_onecall_response)

        OpenWeatherMapOneCallProvider(api_key="my-secret").fetch(lat=1, lon=1)

        qs = requests_mock.last_request.qs
        assert qs["appid"] == ["my-secret"]
        assert qs["exclude"] == ["minutely,daily,alerts"]

    def test_fetch_raises_on_http_error(self, requests_mock):
        requests_mock.get(
            OpenWeatherMapOneCallProvider.BASE_URL, status_code=401)

        with pytest.raises(requests.exceptions.HTTPError):
            OpenWeatherMapOneCallProvider(
                api_key="invalid").fetch(lat=1, lon=1)

    def test_fetch_error_does_not_leak_key(self, requests_mock):
        requests_mock.get(
            OpenWeatherMapOneCallProvider.BASE_URL, status_code=401)

        with pytest.raises(requests.exceptions.HTTPError) as exc_info:
            OpenWeatherMapOneCallProvider(
                api_key="geheim123").fetch(lat=1, lon=1)

        assert "geheim123" not in str(exc_info.value)


# ---------- MeteoblueProvider ----------

class TestMeteoblueProvider:
    def test_fetch_normalizes_data(self, requests_mock, meteoblue_response, fixed_now):
        requests_mock.get(MeteoblueProvider.BASE_URL, json=meteoblue_response)
        fixed_now(datetime(2024, 6, 1, 11, 30))

        result = MeteoblueProvider(api_key="dummy").fetch(lat=53.15, lon=8.16)

        # Werte gelten für die vorangegangene Stunde -> auf Intervallbeginn verschoben
        assert result["forecast"] == {
            "2024-06-01 11:00": 0.2,
            "2024-06-01 12:00": 0.0,
        }
        assert result["date"] == "2024-06-01 11:00"
        assert result["projected_ppt"] == 0.2
        assert result["interval_minutes"] == 60


# ---------- ITWHProvider ----------

@pytest.mark.filterwarnings("ignore::FutureWarning")
class TestITWHProvider:
    def test_init_warns_about_deprecation(self):
        with pytest.warns(FutureWarning, match="ITWH-Provider"):
            ITWHProvider()

    def test_fetch_does_not_modify_response(self, requests_mock, itwh_response):
        original = {**itwh_response, "aktuell": dict(itwh_response["aktuell"])}
        requests_mock.get("https://swat.itwh.de/Vorhersage",
                          json=itwh_response)

        result = ITWHProvider().fetch(lat=53.15, lon=8.16)

        assert result["interval_minutes"] == 5
        assert result["date"] == "2024-06-01 14:00"  # 12:00 UTC -> Sommerzeit
        assert itwh_response["aktuell"] == original["aktuell"]

    # ... bestehende Tests bleiben unverändert


# ---------- OpenMeteoProvider ----------
class TestOpenMeteoProvider:
    def test_fetch_normalizes_data(self, requests_mock, open_meteo_response, fixed_now):
        requests_mock.get(OpenMeteoProvider.BASE_URL, json=open_meteo_response)
        fixed_now(datetime(2024, 6, 1, 0, 30))

        result = OpenMeteoProvider().fetch(lat=53.15, lon=8.16)

        assert result["latitude"] == 53.15
        assert result["longitude"] == 8.16
        # Werte gelten für die vorangegangene Stunde -> auf Intervallbeginn verschoben
        assert result["forecast"] == {
            "2024-05-31 23:00": 0.0,
            "2024-06-01 00:00": 0.5,
            "2024-06-01 01:00": 1.2,
        }
        # "date" ist das Intervall, in dem "jetzt" liegt
        assert result["date"] == "2024-06-01 00:00"
        assert result["projected_ppt"] == 0.5
        assert result["interval_minutes"] == 60

    def test_fetch_sends_correct_params_and_no_key(self, requests_mock, open_meteo_response):
        requests_mock.get(OpenMeteoProvider.BASE_URL, json=open_meteo_response)

        OpenMeteoProvider().fetch(lat=1, lon=2)  # kein api_key nötig

        qs = requests_mock.last_request.qs
        assert qs["latitude"] == ["1"]
        assert qs["longitude"] == ["2"]
        assert qs["hourly"] == ["precipitation"]
        assert "appid" not in qs
        assert "apikey" not in qs

    def test_fetch_raises_on_http_error(self, requests_mock):
        requests_mock.get(OpenMeteoProvider.BASE_URL, status_code=400)

        with pytest.raises(requests.exceptions.HTTPError):
            OpenMeteoProvider().fetch(lat=1, lon=1)

    def test_fetch_error_url_is_redacted_consistently(self, requests_mock):
        # Open-Meteo braucht zwar keinen Key, aber die Fehlerbehandlung soll
        # trotzdem denselben (redigierten) Format-String wie die anderen Provider nutzen
        requests_mock.get(OpenMeteoProvider.BASE_URL, status_code=400)

        with pytest.raises(requests.exceptions.HTTPError) as exc_info:
            OpenMeteoProvider().fetch(lat=1, lon=1)

        assert "400 Error for url" in str(exc_info.value)

# ---------- OpenMeteo15MinProvider ----------


class TestOpenMeteo15MinProvider:
    def test_fetch_normalizes_data(self, requests_mock, open_meteo_15min_response, fixed_now):
        requests_mock.get(OpenMeteo15MinProvider.BASE_URL,
                          json=open_meteo_15min_response)
        fixed_now(datetime(2024, 6, 1, 12, 20))

        result = OpenMeteo15MinProvider().fetch(lat=53.15, lon=8.16)

        # Werte gelten für die vorangegangenen 15 Minuten -> um 15 Minuten verschoben
        assert result["forecast"] == {
            "2024-06-01 11:45": 0.0,
            "2024-06-01 12:00": 0.3,
            "2024-06-01 12:15": 1.1,
            "2024-06-01 12:30": 0.0,
        }
        assert result["date"] == "2024-06-01 12:15"
        assert result["projected_ppt"] == 1.1
        assert result["interval_minutes"] == 15

    def test_fetch_sends_correct_params(self, requests_mock, open_meteo_15min_response):
        requests_mock.get(OpenMeteo15MinProvider.BASE_URL,
                          json=open_meteo_15min_response)

        OpenMeteo15MinProvider().fetch(lat=1, lon=2)

        qs = requests_mock.last_request.qs
        assert qs["minutely_15"] == ["precipitation"]
        assert qs["past_minutely_15"] == ["4"]
        assert qs["forecast_minutely_15"] == ["96"]
        assert "hourly" not in qs


# ---------- Zeit-Helper ----------

def test_shift_to_interval_start():
    shifted = _shift_to_interval_start({"2024-06-01 00:00": 1.0}, 60)
    assert shifted == {"2024-05-31 23:00": 1.0}


HOURLY_FORECAST = {"2024-06-01 12:00": 0.0, "2024-06-01 13:00": 1.0}


class TestCurrentIntervalKey:

    def test_returns_interval_containing_now(self):
        now = datetime(2024, 6, 1, 12, 59)
        assert _current_interval_key(
            HOURLY_FORECAST, 60, now) == "2024-06-01 12:00"

    def test_interval_start_belongs_to_new_interval(self):
        now = datetime(2024, 6, 1, 13, 0)
        assert _current_interval_key(
            HOURLY_FORECAST, 60, now) == "2024-06-01 13:00"

    def test_falls_back_to_nearest_outside_forecast(self):
        now = datetime(2024, 6, 1, 18, 0)
        assert _current_interval_key(
            HOURLY_FORECAST, 60, now) == "2024-06-01 13:00"

    def test_raises_on_empty_forecast(self):
        with pytest.raises(ValueError):
            _current_interval_key({}, 60, datetime(2024, 6, 1))

# ---------- get_provider() Factory ----------


@pytest.mark.parametrize("name, expected_cls", [
    ("openweathermap-onecall", OpenWeatherMapOneCallProvider),
    ("meteoblue", MeteoblueProvider),
    ("open-meteo", OpenMeteoProvider),
    ("open-meteo-15min", OpenMeteo15MinProvider),
    pytest.param("itwh", ITWHProvider,
                 marks=pytest.mark.filterwarnings("ignore::FutureWarning")),
])
def test_get_provider_returns_correct_class(name, expected_cls):
    assert isinstance(get_provider(name, api_key="key"), expected_cls)


def test_get_provider_raises_on_unknown_name():
    with pytest.raises(ValueError, match="Unbekannter Wetter-Provider"):
        get_provider("unbekannt", api_key="key")


# ---------- _to_gmt1() Helper ----------

def test_to_gmt1_adds_one_hour_in_winter():
    utc_dt = datetime(2024, 1, 1, 12, 0, 0)  # Winterzeit, kein DST
    assert _to_gmt1(utc_dt).hour == 13

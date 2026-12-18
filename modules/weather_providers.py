import copy
import re
import warnings
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, TypedDict

import pytz
import requests

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M"
LOCAL_TZ = pytz.timezone("Europe/Berlin")


class WeatherResult(TypedDict):
    """Normalisierte Rückgabe, die jeder Provider liefern muss.

    Alle Zeitstempel sind naive Ortszeit (Europe/Berlin, inkl. Sommerzeit)
    im Format ``TIMESTAMP_FORMAT`` und markieren den *Beginn* ihres Intervalls.
    """
    date: str                    # Beginn des aktuellen Intervalls
    latitude: float
    longitude: float
    projected_ppt: float         # Niederschlag im aktuellen Intervall in mm
    forecast: dict[str, float]   # {Intervallbeginn: mm, ...}
    interval_minutes: int        # Abstand zwischen zwei Forecast-Einträgen


def _to_gmt1(dt_utc: datetime) -> datetime:
    """Konvertiert ein UTC-datetime in die Ortszeit (Europe/Paris als Referenzzone).

    Akzeptiert sowohl naive als auch bereits timezone-aware UTC-Datetimes:
    pytz.localize() wirft einen Fehler, wenn man es auf ein bereits
    "aware" Objekt anwendet, daher die Fallunterscheidung.
    """
    gmt1 = pytz.timezone("Europe/Paris")
    if dt_utc.tzinfo is None:
        dt_utc = pytz.utc.localize(dt_utc)
    return dt_utc.astimezone(gmt1)


def _parse_local(timestamp: str) -> datetime:
    """Parst einen Forecast-Zeitstempel als naive Ortszeit.

    Bewusst ohne Zeitzone: Alle Forecast-Keys und ``_now_local()`` sind naive
    Ortszeit und werden nur untereinander verglichen.
    """
    return datetime.strptime(timestamp, TIMESTAMP_FORMAT)  # noqa: DTZ007


def _now_local() -> datetime:
    """Aktuelle Ortszeit als naives datetime, vergleichbar mit den Forecast-Keys."""
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def _shift_to_interval_start(forecast: dict[str, float], minutes: int) -> dict[str, float]:
    """Verschiebt Zeitstempel vom Intervallende auf den Intervallbeginn.

    Open-Meteo und Meteoblue geben Niederschlag als Summe des *vorangegangenen*
    Intervalls an (Wert bei 13:00 = Regen von 12:00 bis 13:00). Intern markiert
    ein Zeitstempel aber den Beginn seines Intervalls.
    """
    shift = timedelta(minutes=minutes)
    return {
        (_parse_local(ts) - shift).strftime(TIMESTAMP_FORMAT): mm
        for ts, mm in forecast.items()
    }


def _current_interval_key(forecast: dict[str, float], interval_minutes: int,
                          now: datetime | None = None) -> str:
    """Gibt den Zeitstempel des Intervalls zurück, in dem ``now`` liegt.

    Liegt ``now`` außerhalb der Vorhersage, wird der zeitlich nächste
    Intervallbeginn verwendet.

    Raises:
        ValueError: Wenn die Vorhersage leer ist.
    """
    if not forecast:
        raise ValueError("Forecast enthält keine Einträge")

    now = now if now is not None else _now_local()
    interval = timedelta(minutes=interval_minutes)
    for ts in forecast:
        start = _parse_local(ts)
        if start <= now < start + interval:
            return ts
    return min(forecast, key=lambda ts: abs(_parse_local(ts) - now))


def _redact_secrets(url: str) -> str:
    """Entfernt API-Key-Query-Parameter aus einer URL, bevor sie geloggt
    oder in eine Exception-Message eingebettet wird (appid=..., apikey=...).
    Verhindert, dass Keys über Tracebacks/CI-Logs im Klartext landen.
    """
    return re.sub(r"(?i)(appid|apikey)=[^&]+", r"\1=***", url)


class WeatherProvider(ABC):
    """Basis-Interface, das jeder Wetter-Provider implementieren muss."""

    name: str = "base"

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key

    @abstractmethod
    def fetch(self, lat: float, lon: float) -> WeatherResult:
        """Ruft die Wetterdaten für die gegebenen Koordinaten ab und
        normalisiert sie auf das WeatherResult-Format."""
        raise NotImplementedError

    def _request_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """Gemeinsamer HTTP-GET-Helper für alle Provider.

        Request ausführen, bei Fehlerstatus eine HTTPError werfen, dabei aber
        den API-Key aus der URL redigieren, bevor er in die Exception-Message
        wandert (siehe _redact_secrets).
        """
        response = requests.get(url, params=params)
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError:
            safe_url = _redact_secrets(response.url)
            # Response-Body mit ausgeben, hilft bei der Fehlersuche (z.B. Meteoblues
            # "datafeed is not authorized for your api key"). Enthält i.d.R. keine
            # Secrets, da der Key nur in der Request-URL steht, nicht im Body.
            body_excerpt = response.text[:300]
            raise requests.exceptions.HTTPError(
                f"{response.status_code} Error for url: {safe_url} - Body: {body_excerpt}",
                response=response,
            ) from None
        return response.json()


class OpenWeatherMapOneCallProvider(WeatherProvider):
    """Nutzt die OpenWeatherMap One Call API 3.0 (separates Abo nötig,
    aber mit 1.000 Free-Calls/Tag).

    Offen: Die Doku legt nicht fest, ob ``hourly.rain.1h`` die Stunde ab ``dt``
    oder die Stunde davor meint. Die Zeitstempel werden daher nicht verschoben.
    """

    name = "openweathermap-onecall"
    BASE_URL = "https://api.openweathermap.org/data/3.0/onecall"
    INTERVAL_MINUTES = 60

    def fetch(self, lat: float, lon: float) -> WeatherResult:
        params: dict[str, Any] = {
            "lat": lat, "lon": lon, "appid": self.api_key,
            "units": "metric",
            # minutely/daily/alerts brauchen wir nicht -> spart Payload
            "exclude": "minutely,daily,alerts",
        }
        data = self._request_json(self.BASE_URL, params)

        current_gmt1 = _to_gmt1(
            datetime.fromtimestamp(data["current"]["dt"], tz=UTC))
        current_ppt: float = data["current"].get("rain", {}).get("1h", 0.0)

        forecast: dict[str, float] = {}
        for hour in data.get("hourly", []):
            ts = _to_gmt1(datetime.fromtimestamp(hour["dt"], tz=UTC))
            # "rain" fehlt komplett im JSON, wenn es zu der Stunde nicht regnet
            forecast[ts.strftime(TIMESTAMP_FORMAT)] = hour.get(
                "rain", {}).get("1h", 0.0)

        return {
            "date": current_gmt1.strftime(TIMESTAMP_FORMAT),
            "latitude": lat, "longitude": lon,
            "projected_ppt": current_ppt,
            "forecast": forecast,
            "interval_minutes": self.INTERVAL_MINUTES,
        }


class MeteoblueProvider(WeatherProvider):
    """Meteoblue-Paket basic-1h.

    Niederschlag ist die Summe der vorangegangenen Stunde und wird deshalb
    auf den Intervallbeginn verschoben. Offen: ob ``data_1h.time`` standardmäßig
    in Ortszeit oder UTC geliefert wird, ist noch an einer echten Antwort zu prüfen.
    """

    name = "meteoblue"
    BASE_URL = "https://my.meteoblue.com/packages/basic-1h"
    INTERVAL_MINUTES = 60

    def fetch(self, lat: float, lon: float) -> WeatherResult:
        params: dict[str, Any] = {
            "lat": lat, "lon": lon, "apikey": self.api_key, "format": "json",
        }
        data = self._request_json(self.BASE_URL, params)

        times = data["data_1h"]["time"]
        precipitation = data["data_1h"]["precipitation"]  # bereits in mm
        forecast = _shift_to_interval_start(
            dict(zip(times, precipitation)), self.INTERVAL_MINUTES)
        now_key = _current_interval_key(forecast, self.INTERVAL_MINUTES)

        return {
            "date": now_key,
            "latitude": lat, "longitude": lon,
            "projected_ppt": forecast[now_key],
            "forecast": forecast,
            "interval_minutes": self.INTERVAL_MINUTES,
        }


class _OpenMeteoBaseProvider(WeatherProvider):
    """Gemeinsame Logik für die Open-Meteo-Provider. Braucht keinen API-Key.

    Open-Meteo liefert keinen separaten "current"-Wert für den Niederschlag.
    Als projected_ppt wird daher der Wert des Intervalls verwendet, in dem
    die aktuelle Uhrzeit liegt. Niederschlag ist jeweils die Summe des
    vorangegangenen Intervalls und wird auf den Intervallbeginn verschoben.

    Hinweis: Die kostenlose API ist nur für nicht-kommerzielle Nutzung
    freigegeben und verlangt Namensnennung (CC-BY 4.0).
    """

    BASE_URL = "https://api.open-meteo.com/v1/forecast"
    RESOLUTION: ClassVar[str]            # "hourly" oder "minutely_15"
    INTERVAL_MINUTES: ClassVar[int]
    EXTRA_PARAMS: ClassVar[dict[str, Any]] = {}

    def fetch(self, lat: float, lon: float) -> WeatherResult:
        params: dict[str, Any] = {
            "latitude": lat, "longitude": lon,
            self.RESOLUTION: "precipitation",
            "timezone": "Europe/Berlin",
            **self.EXTRA_PARAMS,
        }
        data = self._request_json(self.BASE_URL, params)

        # z.B. "2024-06-01T12:00"
        times = data[self.RESOLUTION]["time"]
        precipitation = data[self.RESOLUTION]["precipitation"]
        raw = {t.replace("T", " "): p for t, p in zip(times, precipitation)}
        forecast = _shift_to_interval_start(raw, self.INTERVAL_MINUTES)
        now_key = _current_interval_key(forecast, self.INTERVAL_MINUTES)

        return {
            "date": now_key,
            "latitude": lat, "longitude": lon,
            "projected_ppt": forecast[now_key],
            "forecast": forecast,
            "interval_minutes": self.INTERVAL_MINUTES,
        }


class OpenMeteoProvider(_OpenMeteoBaseProvider):
    """Open-Meteo mit Stundenwerten (ab 00:00 des aktuellen Tages, 7 Tage)."""

    name = "open-meteo"
    RESOLUTION = "hourly"
    INTERVAL_MINUTES = 60


class OpenMeteo15MinProvider(_OpenMeteoBaseProvider):
    """Open-Meteo mit 15-Minuten-Werten.

    Echte 15-Minuten-Daten gibt es laut Open-Meteo nur für Mitteleuropa und
    Nordamerika; andere Regionen erhalten interpolierte Stundenwerte.
    Abgefragt wird die letzte Stunde (für das laufende Intervall) und die
    nächsten 24 Stunden.
    """

    name = "open-meteo-15min"
    RESOLUTION = "minutely_15"
    INTERVAL_MINUTES = 15
    EXTRA_PARAMS: ClassVar[dict[str, Any]] = {
        "past_minutely_15": 4,       # 1 Stunde zurück
        "forecast_minutely_15": 96,  # 24 Stunden voraus
    }


class ITWHProvider(WeatherProvider):
    """Legacy-Provider mit 5-Minuten-Werten."""

    name = "itwh"
    BASE_URL = "https://swat.itwh.de/Vorhersage"
    INTERVAL_MINUTES = 5

    def __init__(self, api_key: str | None = None) -> None:
        # FutureWarning statt DeprecationWarning: DeprecationWarnings werden
        # außerhalb von __main__ standardmäßig nicht angezeigt, im Betrieb
        # auf dem Pi wäre der Hinweis also unsichtbar.
        warnings.warn("The ITWH-Provider is not working reliably. Use any other provider instead.",
                      FutureWarning, stacklevel=2)
        super().__init__(api_key)

    def fetch(self, lat: float, lon: float) -> WeatherResult:
        params: dict[str, Any] = {"lat": lat, "lon": lon}

        url = self.BASE_URL
        if lat == 0 and lon == 0:
            url = "https://swat.itwh.de/Vorhersage/GetVorhersageTest"
            print("Using test data")

        data = self._request_json(url, params)
        converted_data = self._convert_json_to_gmt1(data)

        return {
            "date": converted_data["vorhersageZeit"],
            "latitude": float(lat),
            "longitude": float(lon),
            "projected_ppt": converted_data["aktuell"][converted_data["vorhersageZeit"]] / 100,
            "forecast": self._convert_100mm_to_mm(converted_data["vorhersage"]),
            "interval_minutes": self.INTERVAL_MINUTES,
        }

    def _convert_100mm_to_mm(self, values: dict[str, float]) -> dict[str, float]:
        return {key: value / 100 for key, value in values.items()}

    def _convert_timestamp_to_gmt1(self, timestamp: str) -> str:
        """Konvertiert einen einzelnen ITWH-Zeitstempel (naiv, UTC) in die Ortszeit."""
        utc_datetime = datetime.strptime(
            timestamp, TIMESTAMP_FORMAT).replace(tzinfo=UTC)
        return utc_datetime.astimezone(pytz.timezone("Europe/Paris")).strftime(TIMESTAMP_FORMAT)

    def _convert_json_to_gmt1(self, input_json: dict[str, Any]) -> dict[str, Any]:
        """Rechnet alle Zeitstempel der ITWH-Antwort in die Ortszeit um.

        Die Eingabe wird nicht verändert.
        """
        converted_json = copy.deepcopy(input_json)

        converted_json["vorhersageZeit"] = self._convert_timestamp_to_gmt1(
            input_json["vorhersageZeit"])
        converted_json["aktuell"] = {
            self._convert_timestamp_to_gmt1(ts): value
            for ts, value in input_json["aktuell"].items()
        }
        converted_json["vorhersage"] = {
            self._convert_timestamp_to_gmt1(ts): value
            for ts, value in input_json["vorhersage"].items()
        }

        return converted_json


PROVIDERS: dict[str, type[WeatherProvider]] = {
    OpenWeatherMapOneCallProvider.name: OpenWeatherMapOneCallProvider,
    MeteoblueProvider.name: MeteoblueProvider,
    OpenMeteoProvider.name: OpenMeteoProvider,
    OpenMeteo15MinProvider.name: OpenMeteo15MinProvider,
    ITWHProvider.name: ITWHProvider,
}


def get_provider(name: str, api_key: str | None = None) -> WeatherProvider:
    try:
        return PROVIDERS[name](api_key=api_key)
    except KeyError:
        raise ValueError(
            f"Unbekannter Wetter-Provider '{name}'. Verfügbar: {', '.join(PROVIDERS)}") from None

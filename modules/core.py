from collections.abc import Sequence
import json
import time
from datetime import datetime, timedelta

import requests

from modules.configuration import automation_config, dashboard_config, user_config
from modules.database import db_insert, dbEntry
from modules.endpoints import send_push_notifications
from modules.hardware import measure_waterlevel, threshold_drain
from modules.structs import WeatherData, task
import pytz

LOCAL_TZ = pytz.timezone("Europe/Berlin")

# Wie lange nach dem geplanten Zeitpunkt noch ausgelöst werden darf,
# z. B. wenn der Pi kurz offline war oder der Zeitpunkt beim Berechnen
# schon knapp in der Vergangenheit lag.
DRAIN_TRIGGER_TOLERANCE_MINUTES = 15
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M"


def parse_timestamp(timestamp: str) -> datetime:
    """Wandelt einen Forecast-Zeitstempel (``"%Y-%m-%d %H:%M"``) in ein naives datetime um."""
    return datetime.strptime(timestamp, TIMESTAMP_FORMAT)


def now_local() -> datetime:
    """Gibt die aktuelle Ortszeit als naives datetime zurück.

    Naiv, damit sie direkt mit den Forecast-Zeitstempeln vergleichbar ist,
    die ebenfalls ohne Zeitzone in Ortszeit vorliegen.
    """
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def drain_is_due(drain_timestamp: str | None, now: datetime,
                 tolerance_minutes: int = DRAIN_TRIGGER_TOLERANCE_MINUTES) -> bool:
    """Prüft, ob der geplante Entwässerungszeitpunkt erreicht ist.

    Args:
        drain_timestamp: Geplanter Start im Format ``"%Y-%m-%d %H:%M"``
            oder ``None``, wenn keine Entwässerung geplant ist.
        now: Aktuelle Ortszeit (naiv).
        tolerance_minutes: Wie viele Minuten nach dem geplanten Zeitpunkt
            noch ausgelöst wird.

    Returns:
        ``True``, wenn ``now`` im Intervall
        ``[drain_timestamp, drain_timestamp + tolerance_minutes)`` liegt.
    """
    if drain_timestamp is None:
        return False
    drain_dt = parse_timestamp(drain_timestamp)
    return drain_dt <= now < drain_dt + timedelta(minutes=tolerance_minutes)


def trigger_drain() -> None:
    """Löst je nach Modus die Entwässerung aus oder empfiehlt sie per Push."""
    notification_message = "Tank Entwässerung empfohlen!"

    if dashboard_config.control_mode:
        # automatischer Modus
        if not automation_config.user_notify:
            task.set_task("threshold_drain",
                          automation_config.auto_drain_amount)
        if automation_config.drain_request:
            automation_config.request_send = True
            send_push_notifications(notification_message)
    else:
        # manueller Modus
        dashboard_config.drain_advised = True
        send_push_notifications(notification_message)


def default_process():

    drain_timestamp = None
    last_triggered_drain: str | None = None
    current_timestamp = None
    rainday = False

    while True:

        print("current task", task.current_task())

        # request Weather Data
        weatherData = WeatherData()
        print("weatherdata type:", type(weatherData))

        # skips the following code if weather data couldn't successfully initialize
        if weatherData is None:
            time.sleep(10)
            continue

        # continues if the timestamp is new (to avoid running code on the same timestamp multiple times)
        if current_timestamp is None or weatherData.date != current_timestamp:

            # Set new Timestamp
            current_timestamp = weatherData.date
            print("current_timestamp: ", current_timestamp)

            # Get Waterlevel
            waterlevel_old = dashboard_config.waterlevel

            # Measure Waterlevel
            max_retries = 5
            retry_counter = 0
            waterlevel_new = waterlevel_old
            while retry_counter < max_retries:
                waterlevel_new = measure_waterlevel()

                if validate_waterlevel(waterlevel_new, waterlevel_old):
                    break
                else:
                    retry_counter += 1
                    time.sleep(2)

            # Set Config Values
            dashboard_config.waterlevel = waterlevel_new
            dashboard_config.current_time = weatherData.date
            dashboard_config.forecast = weatherData.forecast
            dashboard_config.is_draining = False

            print("weatherData.projectedPPT", weatherData.projected_ppt)

            # Calculations
            waterlevel_difference = waterlevel_new - waterlevel_old
            print("waterlevel_difference: ", waterlevel_difference)
            stored_rain_volume = abs(max(waterlevel_difference, 0))
            print("stored_rain_volume: ", stored_rain_volume)
            used_rain_volume = abs(min(waterlevel_difference, 0))
            print("used_rain_volume: ", used_rain_volume)

            total_surface_area = user_config.calculate_total_surface_area()

            try:
                rain_volume = total_surface_area * weatherData.projected_ppt
            except TypeError:
                rain_volume = 0

            # Calculate absolute of actual PPT if surfaces are available and the water difference is positive
            actual_ppt_mm = abs((waterlevel_difference * 1000) /
                                total_surface_area) if total_surface_area > 0 and stored_rain_volume > 0 else 0
            overflow_rain_volume = rain_volume if waterlevel_new >= 0.9 and weatherData.projected_ppt > 0 else 0

            # Set Rainday
            rainday_precipitation_threshold = 2
            try:
                if weatherData.projected_ppt > rainday_precipitation_threshold:
                    rainday = True
                else:
                    rainday = False
            except TypeError:
                rainday = False

            # determine drainage timestamp
            drain_timestamp = find_drain_timestamp(
                weatherData.forecast, weatherData.interval_minutes)

            print("drain_timestamp", drain_timestamp)

            # determine drainage timestamp
            drain_timestamp = find_drain_timestamp(weatherData.forecast,
                                                   weatherData.interval_minutes)
            print("drain_timestamp", drain_timestamp)

            # Send Measured Values to Server
            send_data_to_server(weatherData, waterlevel_new,
                                total_surface_area, drain_timestamp)

            # Set Database Values
            dbEntry.date = weatherData.date
            dbEntry.projected_ppt = weatherData.projected_ppt
            dbEntry.actual_ppt = round(actual_ppt_mm, 2)
            dbEntry.waterlevel = round(waterlevel_new, 2)
            dbEntry.stored = round(stored_rain_volume, 2)
            dbEntry.used = round(used_rain_volume, 2)
            dbEntry.overflow = round(overflow_rain_volume, 2)
            dbEntry.rainday = rainday

            # Store Data in Database
            db_insert(dbEntry)
        else:

            waterlevel_new = measure_waterlevel()
            dashboard_config.waterlevel = waterlevel_new

            print("waiting")
            print("current_timestamp: ", current_timestamp)
            print("drain_timestamp", drain_timestamp)

        # Check drain trigger against the real clock (every loop iteration)
        due = drain_is_due(drain_timestamp, now_local())
        if due and drain_timestamp != last_triggered_drain:
            last_triggered_drain = drain_timestamp
            trigger_drain()
        elif not due and dashboard_config.drain_advised:
            dashboard_config.drain_advised = False

        print("task drain stop: ", task.drain_stopped)

        time.sleep(15)


def drain_process():
    while True:
        if task.current_task() == "threshold_drain":
            print("threshold value_drain")
            threshold_drain()

        if task.current_task() == "default" and task.drain_stopped:
            print("drain stopped in drain process")
            task.set_drain_stopped(False)
            dashboard_config.is_draining = False

        time.sleep(5)


def request_json_data(url):
    response = requests.get(url)
    if response.status_code == 200:
        data = response.json()
        return data
    else:
        print("Failed to fetch JSON data")
        return None


def rain_in_window(values: Sequence[float], start: int,
                   window_minutes: int, interval_minutes: int) -> float:
    """Berechnet die Niederschlagsmenge in einem Zeitfenster ab einem Startindex.

    Jeder Eintrag in ``values`` steht für die Regenmenge eines Intervalls der
    Länge ``interval_minutes``. Ab dem Eintrag ``start`` werden so viele
    Intervalle aufsummiert, wie in ``window_minutes`` passen. Ragt das Fenster
    nur teilweise in ein Intervall hinein, zählt dessen Wert anteilig. Dabei
    wird angenommen, dass der Regen innerhalb des Intervalls gleichmäßig fällt.

    Beispiele:
        5-Minuten-Raster, 15-Minuten-Fenster  -> 3 volle Einträge
        60-Minuten-Raster, 15-Minuten-Fenster -> 15/60 des ersten Eintrags
        60-Minuten-Raster, 90-Minuten-Fenster -> 1 voller + 1/2 Eintrag

    Args:
        values: Niederschlagswerte in mm, chronologisch sortiert.
        start: Index des ersten Eintrags im Fenster.
        window_minutes: Länge des Zeitfensters in Minuten.
        interval_minutes: Zeitlicher Abstand zwischen zwei Einträgen in Minuten
            (z. B. 5 bei ITWH, 60 bei stündlichen Providern).

    Returns:
        Niederschlagsmenge in mm innerhalb des Fensters. Reicht die Vorhersage
        nicht bis zum Fensterende, wird nur bis zum letzten Eintrag summiert.
    """
    total = 0.0
    remaining = window_minutes
    i = start
    while remaining > 0 and i < len(values):
        covered = min(remaining, interval_minutes)
        total += values[i] * covered / interval_minutes
        remaining -= covered
        i += 1
    return total


def find_drain_timestamp(forecast: dict[str, float], interval_minutes: int,
                         now: datetime | None = None) -> str | None:
    """Ermittelt den Zeitpunkt, zu dem der Tank vor Starkregen entwässert werden soll.

    Die Vorhersage wird chronologisch durchlaufen. Intervalle, die bereits
    vollständig in der Vergangenheit liegen, werden übersprungen. Ab jedem
    verbleibenden Eintrag mit Regen wird die Niederschlagsmenge über
    ``automation_config.ppt_trigger_timerange`` Minuten berechnet (siehe
    :func:`rain_in_window`). Beim ersten Fenster, dessen Menge
    ``automation_config.ppt_trigger_value`` überschreitet, wird der Regenbeginn
    abzüglich ``automation_config.preemptive_drain_time`` Minuten zurückgegeben.

    Args:
        forecast: Vorhersage als ``{"%Y-%m-%d %H:%M": mm}``, chronologisch
            sortiert. Jeder Zeitstempel markiert den Beginn seines Intervalls.
        interval_minutes: Zeitlicher Abstand zwischen zwei Einträgen in Minuten.
        now: Bezugszeitpunkt (naive Ortszeit). Standard ist die aktuelle
            Uhrzeit; ein fester Wert ist vor allem für Tests gedacht.

    Returns:
        Start der Entwässerung im Format ``"%Y-%m-%d %H:%M"`` oder ``None``,
        wenn kein Fenster den Schwellwert überschreitet oder die Konfiguration
        bzw. die Vorhersage ungültige Werte enthält.
    """
    try:
        keys = list(forecast.keys())
        values = list(forecast.values())
        window = int(automation_config.ppt_trigger_timerange)
        threshold = float(automation_config.ppt_trigger_value)
        now = now if now is not None else now_local()
        interval = timedelta(minutes=interval_minutes)

        for i, value in enumerate(values):
            if value == 0:
                continue
            # Intervall ist schon vorbei -> nicht mehr relevant
            if parse_timestamp(keys[i]) + interval <= now:
                continue
            if rain_in_window(values, i, window, interval_minutes) > threshold:
                return subtract_from_timestamp(
                    keys[i], automation_config.preemptive_drain_time)
        return None
    except (TypeError, ValueError):
        return None


def subtract_from_timestamp(timestamp: str, minutes: int | str) -> str:
    new_dt = parse_timestamp(timestamp) - timedelta(minutes=int(minutes))
    return new_dt.strftime(TIMESTAMP_FORMAT)


def send_data_to_server(weatherData, waterlevel_new, total_surface_area, param_drain_timestamp):
    data = {
        "messungsZeit": weatherData.date,
        "lat": weatherData.latitude,
        "lon": weatherData.longitude,
        "dachflaeche": total_surface_area,
        "gemessen": waterlevel_new,
        "entwaesserung": dashboard_config.is_draining,
        "entwaesserungsZeit": param_drain_timestamp,
        "macAdresse": dashboard_config.mac_address,
    }

    json_data = json.dumps(data)

    url = 'https://swat.itwh.de/Vorhersage/PostRegentonneData'

    response = requests.post(url, data=json_data, headers={
                             'Content-Type': 'application/json'})

    if response.status_code == 200:
        print("Data sent successfully")
        print("Response:", response.json())
    else:
        print("Failed to send data")
        print("Status Code:", response.status_code)
        print("Response:", response.text)


def validate_waterlevel(new_level, old_level):
    if new_level < 0 or new_level > 1:
        return False
    if abs(new_level - old_level) > 0.5:
        return False
    return True

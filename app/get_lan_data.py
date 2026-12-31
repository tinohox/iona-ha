"""Aktuelle Verbrauchsdaten von der lokalen iONA Box auslesen.

Kommuniziert über das lokale Netzwerk mit der iONA Box,
liest Momentanleistung (W), Gesamtverbrauch (kWh) und
Gesamteinspeisung (kWh) aus und schreibt in meter_db.json.
"""

import os
import ast
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from tinydb import TinyDB, Query

try:  # als Paket (Home Assistant)
    from .fetch_utils import (
        AtomicJSONStorage,
        ERR_AUTH,
        ERR_CONFIG,
        ERR_HTTP,
        ERR_UNREACHABLE,
        FetchResult,
        newest,
        parse_ts,
        quarantine_corrupt_db,
        ts_allows_update,
        value_allows_update,
    )
except ImportError:  # direkter Aufruf: python app/get_lan_data.py
    from fetch_utils import (  # type: ignore[no-redef]
        AtomicJSONStorage,
        ERR_AUTH,
        ERR_CONFIG,
        ERR_HTTP,
        ERR_UNREACHABLE,
        FetchResult,
        newest,
        parse_ts,
        quarantine_corrupt_db,
        ts_allows_update,
        value_allows_update,
    )

_LOGGER = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_DIR = os.path.join(BASE_DIR, "env")
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "meter_db.json")

TZ_LOCAL = ZoneInfo("Europe/Berlin")

SOURCE = "LAN"

# Unterhalb dieser Last gilt das Importregister als stehend. Nur dann ist eine
# gemeldete Momentanleistung von 0 W glaubwürdig (Issue #6: PV und Speicher
# decken das Haus vollständig, am Netzanschluss fließt wirklich nichts).
# Die Register zählen in ganzen Wattstunden – bei 50 W dauert eine Wattstunde
# 72 Sekunden, so lange braucht der Nachweis "Register steht" mindestens.
_IMPORT_IDLE_WATT = 50


def _read_env(filename: str) -> dict:
    env: dict[str, str] = {}
    filepath = os.path.join(ENV_DIR, filename)
    try:
        with open(filepath, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"')
    except FileNotFoundError:
        pass
    return env


def _fetch_data(url: str, access_token: str) -> tuple[dict | None, str | None]:
    """Verbrauchsdaten von der iONA Box abrufen.

    Liefert (Daten, Fehlerursache). Die Ursache wird bis zur Benachrichtigung
    durchgereicht – ein 401 bedeutet etwas völlig anderes als ein Timeout.
    """
    headers = {
        "Authorization": f'N2G-LAN-USER token="{access_token}"',
        "accept": "application/json",
    }
    try:
        response = requests.get(url, headers=headers, timeout=5)
        if response.status_code == 401:
            _LOGGER.debug("LAN-Daten: 401 – Token nicht gültig")
            return None, ERR_AUTH
        if response.status_code == 200:
            return response.json(), None
        _LOGGER.debug("LAN-Daten: API-Fehler %d", response.status_code)
        return None, ERR_HTTP
    except requests.RequestException as err:
        # debug, nicht warning: Der Abruf läuft im 5-Sekunden-Takt, eine
        # dauerhaft abwesende Box erzeugte sonst rund 17 000 Meldungen pro
        # Tag. Den Zustandswechsel meldet der DataManager einmalig auf INFO
        # und schickt eine ursachenabhängige Benachrichtigung.
        _LOGGER.debug("LAN-Daten: Verbindungsfehler – %s", err)
        return None, ERR_UNREACHABLE


def _parse_power(raw_value: int | None) -> int | None:
    """Momentanleistung korrigieren (Überlauf-Werte).

    Eine gemeldete 0 wird hier ausdrücklich **nicht** verworfen: Ob sie "kein
    Wert" oder "wirklich 0 W" bedeutet, hängt davon ab, ob gleichzeitig Strom
    über den Zähler fließt. Diese Frage beantwortet `_import_load_watt()` in
    `run()`, wo der gespeicherte Zählerstand zum Vergleich bereitsteht.
    """
    if raw_value is None:
        return None
    if raw_value > 9_000_000:
        return raw_value - 16_777_216
    return raw_value


def _import_load_watt(entry: dict, new_value, new_ts) -> float | None:
    """Welche Last belegt das Importregister seit seiner letzten Änderung (W)?

    Zwei Fälle, beide aus den bereits gespeicherten Werten ableitbar:

    - **Das Register ist gestiegen.** Dann ergibt der Zuwachs geteilt durch die
      Zeit seit der letzten Änderung die tatsächlich geflossene Leistung.
    - **Das Register steht.** Dann liefert die noch ausstehende Wattstunde eine
      **Obergrenze**: Wer nach 72 Sekunden noch keine volle Wattstunde gezählt
      hat, zieht weniger als 50 W.

    Verglichen werden ausschließlich die Zeitstempel der Box, nie die lokale
    Uhr: Beide stammen aus derselben Quelle, ein Uhrversatz zwischen Box und
    Home Assistant kann das Ergebnis damit nicht verfälschen.

    Nur `Gesamtverbrauch` wird ausgewertet. Nicht `Gesamteinspeisung`: Bei
    PV-Überschuss läuft das Exportregister, während am Bezug tatsächlich
    nichts anliegt – genau die Anlage, um die es hier geht, fiele sonst wieder
    durch.

    None = nicht beurteilbar (kein gespeicherter Zählerstand, keine
    vergleichbaren Zeitstempel). Der Aufrufer wertet das wie "Register läuft"
    und verwirft die 0 – das entspricht dem geprüften Verhalten aus 2.3.4 und
    verfälscht im Zweifel keinen Messwert.
    """
    old_value = entry.get("Gesamtverbrauch")
    if old_value is None or new_value is None:
        return None

    old_dt = parse_ts(entry.get("Gesamtverbrauch_timestamp"))
    new_dt = parse_ts(new_ts)
    if old_dt is None or new_dt is None:
        return None
    if (old_dt.tzinfo is None) != (new_dt.tzinfo is None):
        return None

    seconds = (new_dt - old_dt).total_seconds()
    if seconds <= 0:
        return None

    try:
        delta_wh = (float(new_value) - float(old_value)) * 1000
    except (TypeError, ValueError):
        return None

    if delta_wh <= 0:
        # Kein Zuwachs: die ausstehende Wattstunde begrenzt die Last.
        return 3600.0 / seconds
    return delta_wh * 3600.0 / seconds


def _accept(
    key: str, entry: dict, new_value, new_ts, rejected: dict,
    accept_decrease: bool = False,
) -> bool:
    """Prüft, ob ein Messwert den gespeicherten ersetzen darf.

    Drei Bedingungen, in dieser Reihenfolge:

    1. Der Wert muss sich tatsächlich unterscheiden. Die Box stempelt jeden
       Messwert mit der **Abrufzeit**, nicht mit dem Messzeitpunkt – eine
       eingefrorene Box liefert also unverändert dieselben Werte mit immer
       neuem `time`. Würde man das schreiben, sähe jeder Stillstand wie ein
       frischer Messwert aus, und weder das Log noch der Web-Fallback könnten
       ihn je bemerken. Bleibt der Wert gleich, bleibt deshalb auch sein
       Zeitstempel stehen; er bedeutet damit "seit wann steht dieser Wert".
    2. Der Zeitstempel muss den Wert als neuer ausweisen (oder unvergleichbar
       sein).
    3. Zählerstände dürfen nicht sinken – außer `accept_decrease` ist
       gesetzt. Das geschieht nur, wenn der Nutzer die Übernahme im
       Options-Flow bestätigt hat (Zählertausch).
    """
    if entry.get(key) == new_value:
        return False
    if not ts_allows_update(new_ts, entry.get(f"{key}_timestamp")):
        return False
    if not value_allows_update(key, new_value, entry.get(key)):
        if accept_decrease:
            _LOGGER.warning(
                "LAN-Daten: %s von %s auf %s übernommen (manuell bestätigt)",
                key, entry.get(key), new_value,
            )
            return True
        # Bewusst debug: Sobald die Cloud einmal einen höheren Zählerstand
        # geschrieben hat, wird der niedrigere LAN-Wert im 5-Sekunden-Takt
        # abgelehnt. Als warning wären das rund 17 000 Meldungen pro Tag,
        # ausgerechnet bei dem Nutzer, dem gerade geholfen wird. Den Zustand
        # meldet der DataManager einmalig beim Wechsel.
        _LOGGER.debug(
            "LAN-Daten: %s würde von %s auf %s sinken – verworfen "
            "(Zählerstände dürfen nicht zurückgehen)",
            key, entry.get(key), new_value,
        )
        rejected[key] = (entry.get(key), new_value)
        return False
    return True


def run(accept_decrease: bool = False) -> FetchResult:
    """Hauptfunktion: Daten von der iONA Box lesen und in DB schreiben.

    `accept_decrease=True` übernimmt gesunkene Zählerstände (siehe `_accept`).
    """
    # Zugangsdaten laden
    secrets = _read_env("secrets-n2g.env")
    iona_box = secrets.get("IONA_BOX")
    if not iona_box:
        _LOGGER.error("IONA_BOX nicht in secrets-n2g.env gesetzt")
        return FetchResult(False, source=SOURCE, error=ERR_CONFIG)

    lan_env = _read_env("LanToken.env")
    data_raw = lan_env.get("DATA")
    if not data_raw:
        _LOGGER.debug("LAN-Token (DATA) nicht vorhanden – überspringe")
        return FetchResult(False, source=SOURCE, error=ERR_CONFIG)

    try:
        data_dict = ast.literal_eval(data_raw)
        access_token = data_dict["user_lan_token"]
    except (ValueError, KeyError, TypeError) as err:
        _LOGGER.error("LAN-Token Parsing fehlgeschlagen: %s", err)
        return FetchResult(False, source=SOURCE, error=ERR_CONFIG)

    # Daten abrufen (Erreichbarkeit deckt der Request-Timeout selbst ab)
    url = f"http://{iona_box}/meter/now"
    data, reason = _fetch_data(url, access_token)
    if data is None:
        return FetchResult(False, source=SOURCE, error=reason)

    # Momentanleistung
    try:
        power_raw = data["elec"]["power"]["now"]["value"]
        power_ts_epoch = data["elec"]["power"]["now"]["time"]
    except (KeyError, TypeError):
        power_raw = None
        power_ts_epoch = None

    momentanleistung = _parse_power(power_raw)
    momentanleistung_ts = (
        datetime.fromtimestamp(power_ts_epoch, tz=TZ_LOCAL).isoformat()
        if power_ts_epoch
        else None
    )

    # Gesamtverbrauch (Import)
    try:
        import_raw = data["elec"]["import"]["now"]["value"]
        import_ts_epoch = data["elec"]["import"]["now"]["time"]
    except (KeyError, TypeError):
        import_raw = None
        import_ts_epoch = None

    gesamtverbrauch = import_raw / 1000 if import_raw not in (None, 0) else None
    gesamtverbrauch_ts = (
        datetime.fromtimestamp(import_ts_epoch, tz=TZ_LOCAL).isoformat()
        if import_ts_epoch
        else None
    )

    # Gesamteinspeisung (Export)
    try:
        export_raw = data["elec"]["export"]["now"]["value"]
        export_ts_epoch = data["elec"]["export"]["now"]["time"]
    except (KeyError, TypeError):
        export_raw = None
        export_ts_epoch = None

    gesamteinspeisung = export_raw / 1000 if export_raw not in (None, 0) else None
    gesamteinspeisung_ts = (
        datetime.fromtimestamp(export_ts_epoch, tz=TZ_LOCAL).isoformat()
        if export_ts_epoch
        else None
    )

    measurement_time = newest(
        momentanleistung_ts, gesamtverbrauch_ts, gesamteinspeisung_ts
    )

    # In TinyDB schreiben
    os.makedirs(DATA_DIR, exist_ok=True)
    Device = Query()

    quarantine_corrupt_db(DB_PATH)

    updated = False
    rejected: dict = {}
    written: list[str] = []

    with TinyDB(DB_PATH, storage=AtomicJSONStorage) as db:
        result = db.search(Device.device_id == "Stromzaehler")
        if result:
            entry = result[0]

            # Eine gemeldete 0 W bewerten, BEVOR der neue Zählerstand
            # geschrieben wird: Danach trägt die gespeicherte Zeitmarke die
            # Zeit dieses Laufs, und die Bewegung des Registers wäre nicht
            # mehr ablesbar.
            if momentanleistung == 0:
                last_watt = _import_load_watt(
                    entry, gesamtverbrauch, gesamtverbrauch_ts
                )
                if last_watt is None or last_watt > _IMPORT_IDLE_WATT:
                    # Der Zähler zählt weiter, die Box meldet trotzdem 0 –
                    # das ist kein Messwert (Issue #2).
                    _LOGGER.debug(
                        "LAN-Daten: 0 W verworfen, Importregister entspricht "
                        "%s", "unbekannter Last" if last_watt is None
                        else f"{round(last_watt)} W",
                    )
                    momentanleistung = None

            if gesamtverbrauch is not None and _accept(
                "Gesamtverbrauch", entry, gesamtverbrauch, gesamtverbrauch_ts, rejected,
                accept_decrease,
            ):
                entry["Gesamtverbrauch"] = gesamtverbrauch
                entry["Gesamtverbrauch_timestamp"] = gesamtverbrauch_ts
                updated = True
                written.append("Gesamtverbrauch")

            if gesamteinspeisung is not None and _accept(
                "Gesamteinspeisung", entry, gesamteinspeisung, gesamteinspeisung_ts, rejected,
                accept_decrease,
            ):
                entry["Gesamteinspeisung"] = gesamteinspeisung
                entry["Gesamteinspeisung_timestamp"] = gesamteinspeisung_ts
                updated = True
                written.append("Gesamteinspeisung")

            if momentanleistung is not None and _accept(
                "Momentanleistung", entry, momentanleistung, momentanleistung_ts, rejected,
                accept_decrease,
            ):
                entry["Momentanleistung"] = momentanleistung
                entry["Momentanleistung_timestamp"] = momentanleistung_ts
                updated = True
                written.append("Momentanleistung")

            if updated:
                entry["source"] = SOURCE
                db.update(entry, Device.device_id == "Stromzaehler")
                _LOGGER.debug("LAN-Daten: DB aktualisiert (Quelle: LAN)")
        else:
            # Erster Eintrag: Ohne gespeicherten Zählerstand lässt sich eine
            # gemeldete 0 nicht gegenprüfen. Sie wird verworfen; ab dem
            # nächsten Abruf greift die Prüfung oben.
            if momentanleistung == 0:
                momentanleistung = None

            insert_data = {"device_id": "Stromzaehler", "source": SOURCE}
            if gesamtverbrauch is not None:
                insert_data.update(
                    Gesamtverbrauch=gesamtverbrauch,
                    Gesamtverbrauch_unit="kWh",
                    Gesamtverbrauch_timestamp=gesamtverbrauch_ts,
                )
            if momentanleistung is not None:
                insert_data.update(
                    Momentanleistung=momentanleistung,
                    Momentanleistung_unit="W",
                    Momentanleistung_timestamp=momentanleistung_ts,
                )
            if gesamteinspeisung is not None:
                insert_data.update(
                    Gesamteinspeisung=gesamteinspeisung,
                    Gesamteinspeisung_unit="kWh",
                    Gesamteinspeisung_timestamp=gesamteinspeisung_ts,
                )
            db.insert(insert_data)
            updated = True
            written = [k for k in ("Gesamtverbrauch", "Gesamteinspeisung",
                                   "Momentanleistung") if k in insert_data]
            _LOGGER.info("LAN-Daten: Neuer Zähler-Eintrag erstellt")

    return FetchResult(
        True,
        updated=updated,
        source=SOURCE,
        measurement_time=measurement_time,
        rejected_decrease=bool(rejected),
        rejected_values=rejected,
        power_missing=momentanleistung is None,
        written=tuple(written),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(0 if run() else 1)

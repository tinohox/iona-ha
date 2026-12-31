#!/usr/bin/env python3
"""Tests für den Zählerdaten-Pfad (LAN, Cloud, Persistenz, Backup).

Aufruf siehe tests/README.md. Kein pytest nötig – das Skript meldet sich mit
Exit-Code 1, wenn ein Fall fehlschlägt.

Reihenfolge ist Absicht: zuerst die Datenerhalt-Garantien, danach die
Funktion. Fällt eine Garantie, darf nicht ausgeliefert werden.
"""

import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "app"))

TZ = timezone(timedelta(hours=2))
_FAILS: list[str] = []


def check(name, got, want):
    ok = got == want
    if not ok:
        _FAILS.append(f"{name}: erwartet {want!r}, war {got!r}")
    print(f"{'OK  ' if ok else 'FEHL'}  {name:<62} = {got!r}")


def section(title):
    print(f"\n=== {title} ===")


# --------------------------------------------------------------------------
#  Home Assistant stubben (nur, was data_manager/env_backup wirklich nutzen)
# --------------------------------------------------------------------------

def _stub_homeassistant():
    def mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    mod("homeassistant")
    mod("homeassistant.core", HomeAssistant=object)
    mod("homeassistant.config_entries", ConfigEntry=object)
    mod("homeassistant.helpers")
    mod("homeassistant.helpers.event",
        async_track_point_in_time=lambda *a, **k: None,
        async_track_time_interval=lambda *a, **k: (lambda: None))
    mod("homeassistant.helpers.config_validation",
        config_entry_only_config_schema=lambda d: None)
    mod("homeassistant.util")
    mod("homeassistant.util.dt",
        now=lambda: datetime.now(TZ),
        parse_datetime=datetime.fromisoformat,
        as_local=lambda d: d.replace(tzinfo=TZ))
    mod("homeassistant.components")
    mod("homeassistant.components.http", StaticPathConfig=object)
    mod("homeassistant.components.persistent_notification",
        async_create=lambda *a, **k: None, async_dismiss=lambda *a, **k: None)


# --------------------------------------------------------------------------
#  Nachgebaute Box und Cloud
# --------------------------------------------------------------------------

BOX = {"payload": None}
CLOUD = {"payload": None}


class _Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


def _fake_get(url, **kw):
    if "/meter/now" in url:
        if BOX["payload"] is None:
            import requests
            raise requests.RequestException("box offline")
        return _Resp(BOX["payload"])
    return _Resp(CLOUD["payload"])


def box_payload(epoch, power, imp, exp):
    """Die Box stempelt ALLE Register mit derselben Abrufzeit."""
    return {"elec": {
        "power": {"now": {"value": power, "time": epoch}},
        "import": {"now": {"value": imp, "time": epoch}},
        "export": {"now": {"value": exp, "time": epoch}},
    }}


def cloud_payload(ts, power, summation):
    return {"data": {"electricity": {
        "timestamp": ts, "power": power, "current_summation": summation}}}


def setup_modules():
    """Frisches Datenverzeichnis, Module darauf umbiegen."""
    import get_lan_data, get_web_data
    tmp = tempfile.mkdtemp()
    env, data = os.path.join(tmp, "env"), os.path.join(tmp, "data")
    os.makedirs(env)
    os.makedirs(data)
    with open(os.path.join(env, "secrets-n2g.env"), "w") as f:
        f.write("IONA_BOX=192.168.1.50\n")
    with open(os.path.join(env, "LanToken.env"), "w") as f:
        f.write("DATA={'user_lan_token': 'tok'}\n")
    with open(os.path.join(env, "WebToken.env"), "w") as f:
        f.write("ACCESS_TOKEN=abc\n")
    for m in (get_lan_data, get_web_data):
        m.ENV_DIR, m.DATA_DIR = env, data
        m.DB_PATH = os.path.join(data, "meter_db.json")
        m.requests.get = _fake_get
    return tmp, data


def entry():
    import get_lan_data
    with open(get_lan_data.DB_PATH) as f:
        return list(json.load(f)["_default"].values())[0]


EPOCH = int(datetime(2026, 9, 14, 18, 0, 0, tzinfo=TZ).timestamp())


# --------------------------------------------------------------------------
#  Teil A – Datenerhalt-Garantien
# --------------------------------------------------------------------------

def test_value_guard():
    section("G · Zählerstände können nicht sinken")
    from fetch_utils import value_allows_update
    check("Gesamtverbrauch darf steigen",
          value_allows_update("Gesamtverbrauch", 11722, 11721), True)
    check("Gesamtverbrauch darf nicht sinken",
          value_allows_update("Gesamtverbrauch", 11000, 11721), False)
    check("Einspeisung >0 auf 0 verworfen",
          value_allows_update("Gesamteinspeisung", 0, 105.6), False)
    check("Momentanleistung darf sinken",
          value_allows_update("Momentanleistung", -412, 3000), True)
    check("ohne Altwert immer erlaubt",
          value_allows_update("Gesamtverbrauch", 11721, None), True)


def test_no_key_ever_removed():
    section("G · Kein Key verschwindet aus dem Datensatz")
    import get_lan_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 3000, 11_721_176, 105_621)
    get_lan_data.run()
    before = set(entry().keys())
    check("Einspeisung zunächst vorhanden", "Gesamteinspeisung" in before, True)

    # Nacht: Export meldet 0 -> Wert wird gar nicht erst gelesen
    BOX["payload"] = box_payload(EPOCH + 60, 3100, 11_721_200, 0)
    get_lan_data.run()
    check("Einspeisungs-Key bleibt erhalten",
          "Gesamteinspeisung" in entry(), True)
    check("Einspeisungs-Wert unverändert",
          entry()["Gesamteinspeisung"], 105.621)

    # Unveränderte Antwort schreibt gar nichts -> Keys bleiben ebenfalls
    r = get_lan_data.run()
    check("unveränderte Antwort schreibt nichts", r.updated, False)
    check("Key-Bestand identisch", set(entry().keys()), before)


def test_backup_survives_hacs_update():
    section("G · Backup überlebt ein HACS-Update")
    _stub_homeassistant()
    sys.path.insert(0, os.path.join(REPO, "..", "pkgroot_dummy"))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "env_backup_test", os.path.join(REPO, "env_backup.py"))
    eb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(eb)

    root = tempfile.mkdtemp()
    storage = os.path.join(root, ".storage")
    os.makedirs(storage)

    class FakeHass:
        class config:
            @staticmethod
            def path(sub):
                # hass.config.path(".storage") -> <config>/.storage
                return os.path.join(root, sub)

    # env_backup leitet app/ aus seinem eigenen __file__ ab -> umbiegen
    eb.__file__ = os.path.join(root, "env_backup.py")
    app_data = os.path.join(root, "app", "data")
    app_env = os.path.join(root, "app", "env")
    os.makedirs(app_data)
    os.makedirs(app_env)

    good = {"_default": {"1": {"device_id": "Stromzaehler",
                              "Gesamtverbrauch": 15418.5,
                              "Gesamteinspeisung": 153.4}}}
    with open(os.path.join(app_data, "meter_db.json"), "w") as f:
        json.dump(good, f)
    with open(os.path.join(app_env, "secrets-n2g.env"), "w") as f:
        f.write("IONA_BOX=1.2.3.4\n")

    eb.backup_env_files(FakeHass)
    backup_db = os.path.join(storage, "iona_data_backup", "meter_db.json")
    check("Backup angelegt", os.path.isfile(backup_db), True)

    # HACS löscht app/data, HA läuft weiter, LAN legt Rumpf-Datensatz an
    os.remove(os.path.join(app_data, "meter_db.json"))
    with open(os.path.join(app_data, "meter_db.json"), "w") as f:
        json.dump({"_default": {"1": {"device_id": "Stromzaehler"}}}, f)
    eb.backup_env_files(FakeHass)

    with open(backup_db) as f:
        still = list(json.load(f)["_default"].values())[0]
    check("Backup NICHT durch Rumpf-Datensatz ersetzt",
          still.get("Gesamtverbrauch"), 15418.5)

    # Env-Backup darf ebenfalls nicht verschwinden, wenn app/env leer ist
    os.remove(os.path.join(app_env, "secrets-n2g.env"))
    eb.backup_env_files(FakeHass)
    check("env-Backup überlebt leeres app/env",
          os.path.isfile(os.path.join(storage, "iona_env_backup",
                                      "secrets-n2g.env")), True)

    # Restore pro Datei, obwohl andere JSONs vorhanden sind
    os.remove(os.path.join(app_data, "meter_db.json"))
    with open(os.path.join(app_data, "spotpreise_db.json"), "w") as f:
        json.dump({}, f)
    eb.restore_env_from_backup(FakeHass)
    check("meter_db.json trotz anderer JSONs wiederhergestellt",
          os.path.isfile(os.path.join(app_data, "meter_db.json")), True)

    # Keine .tmp-Reste, die als Datenbestand zählen würden
    leftovers = [f for f in os.listdir(os.path.join(storage, "iona_data_backup"))
                 if f.endswith(".tmp")]
    check("keine .tmp-Reste im Backup", leftovers, [])


# --------------------------------------------------------------------------
#  Teil B – Funktion
# --------------------------------------------------------------------------

def test_frozen_box_is_visible():
    section("F · Eingefrorene Box wird erkannt (der Kern des Fixes)")
    import get_lan_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_418_500, 0)
    r = get_lan_data.run()
    check("erster Abruf schreibt", r.updated, True)
    ts_first = entry()["Gesamtverbrauch_timestamp"]

    # Box liefert unverändert dieselben Werte, aber mit frischer Abrufzeit
    for step in (60, 120, 600):
        BOX["payload"] = box_payload(EPOCH + step, 800, 15_418_500, 0)
        r = get_lan_data.run()
    check("eingefrorene Box: updated bleibt False", r.updated, False)
    check("Zeitstempel rückt NICHT vor",
          entry()["Gesamtverbrauch_timestamp"], ts_first)

    # Sobald sich der Wert ändert, läuft alles wieder
    BOX["payload"] = box_payload(EPOCH + 660, 850, 15_418_600, 0)
    r = get_lan_data.run()
    check("Werteänderung schreibt wieder", r.updated, True)
    check("Zeitstempel rückt vor",
          entry()["Gesamtverbrauch_timestamp"] != ts_first, True)


def test_web_does_not_steal_power():
    section("F · Cloud überschreibt die Momentanleistung nicht, solange LAN lebt")
    import get_lan_data, get_web_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_418_500, 0)
    get_lan_data.run()

    # Cloud ist beim Zählerstand voraus, bei der Leistung veraltet
    CLOUD["payload"] = cloud_payload(
        "2026-09-14T18:20:00+02:00", 300, 15_419_000)
    r = get_web_data.run(lan_alive=True)
    check("Zählerstand korrigiert", entry()["Gesamtverbrauch"], 15419.0)
    check("Momentanleistung bleibt LAN-Wert", entry()["Momentanleistung"], 800)
    check("Datenquelle bleibt LAN", entry()["source"], "LAN")
    check("Abruf meldet Änderung", r.updated, True)


def test_web_takes_over_when_lan_silent():
    section("F · Cloud übernimmt, wenn LAN stumm ist")
    import get_lan_data, get_web_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_418_500, 0)
    get_lan_data.run()

    CLOUD["payload"] = cloud_payload(
        "2026-09-14T18:30:00+02:00", 300, 15_419_000)
    get_web_data.run(lan_alive=False)
    check("Momentanleistung von der Cloud", entry()["Momentanleistung"], 300)
    check("Datenquelle wechselt auf WEB", entry()["source"], "WEB")


def test_web_cannot_lower_counter():
    section("F · Cloud kann den Zählerstand nicht senken")
    import get_lan_data, get_web_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_419_557, 0)
    get_lan_data.run()
    before = entry()["Gesamtverbrauch"]
    # Realer Normalfall: die Cloud hinkt dem LAN-Register hinterher
    CLOUD["payload"] = cloud_payload(
        "2026-09-14T18:30:00+02:00", 835, 15_419_384)
    r = get_web_data.run(lan_alive=True)
    check("Zählerstand unverändert", entry()["Gesamtverbrauch"], before)
    check("nichts geschrieben", r.updated, False)
    check("Datenquelle bleibt LAN", entry()["source"], "LAN")


def test_lan_unreachable():
    section("F · Box nicht erreichbar")
    import get_lan_data
    setup_modules()
    BOX["payload"] = None
    r = get_lan_data.run()
    check("success False", r.success, False)
    check("falsy für 'if ok:'", bool(r), False)


def test_datamanager_signals():
    section("F · DataManager: Stillstands- und Stummheits-Signal")
    _stub_homeassistant()
    import importlib.util
    pkg = types.ModuleType("iona")
    pkg.__path__ = [REPO]
    sys.modules["iona"] = pkg
    from iona.data_manager import IonaDataManager, _DATA_DIR
    from iona.const import MAX_METER_MEASUREMENT_AGE

    db = os.path.join(_DATA_DIR, "meter_db.json")
    backup = db + ".testbackup"
    had = os.path.isfile(db)
    if had:
        os.replace(db, backup)

    def write(**fields):
        e = {"device_id": "Stromzaehler", "source": "LAN"}
        e.update(fields)
        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(db, "w") as f:
            json.dump({"_default": {"1": e}}, f)

    def iso(minutes_ago):
        return (datetime.now(TZ) - timedelta(minutes=minutes_ago)).isoformat()

    try:
        age = IonaDataManager._meter_measurement_age

        write(Gesamtverbrauch=1.0, Gesamtverbrauch_timestamp=iso(0),
              Momentanleistung=800, Momentanleistung_timestamp=iso(0))
        check("frischer Zählerstand → kein Fallback",
              age() < MAX_METER_MEASUREMENT_AGE, True)

        # Konstante Last: Leistung steht, Zählerstand läuft → KEIN Fallback
        write(Gesamtverbrauch=1.0, Gesamtverbrauch_timestamp=iso(0),
              Momentanleistung=800, Momentanleistung_timestamp=iso(30))
        check("konstante Leistung löst NICHT aus",
              age() < MAX_METER_MEASUREMENT_AGE, True)

        # Der Zielfall
        write(Gesamtverbrauch=1.0, Gesamtverbrauch_timestamp=iso(8 * 60),
              Momentanleistung=800, Momentanleistung_timestamp=iso(0))
        check("stehender Zählerstand löst aus",
              age() >= MAX_METER_MEASUREMENT_AGE, True)
        check("Alter ≈ 8 h", int(age() // 3600), 8)

        write(Momentanleistung=800, Momentanleistung_timestamp=iso(0))
        check("ohne Gesamtverbrauch → None", age(), None)

        os.remove(db)
        check("ohne DB → None", age(), None)

        # Stummheits-Signal
        mgr = IonaDataManager.__new__(IonaDataManager)
        mgr._lan_last_success = None
        mgr._max_lan_silence = 60
        check("beim Start gilt LAN als stumm", mgr._lan_is_silent(), True)
        import time as _t
        mgr._lan_last_success = _t.monotonic()
        check("nach Erfolg nicht stumm", mgr._lan_is_silent(), False)
        mgr._lan_last_success = _t.monotonic() - 120
        check("nach 120 s stumm", mgr._lan_is_silent(), True)
    finally:
        if os.path.isfile(db):
            os.remove(db)
        if had:
            os.replace(backup, db)


def test_atomic_storage():
    section("G · Schreibvorgänge sind atomar")
    import threading
    from fetch_utils import AtomicJSONStorage
    from tinydb import TinyDB

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "meter_db.json")

    with TinyDB(path, storage=AtomicJSONStorage) as db:
        db.insert({"device_id": "Stromzaehler", "Gesamtverbrauch": 1.0})

    torn = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    json.loads(fh.read())
            except FileNotFoundError:
                torn.append("fehlt")
            except ValueError:
                torn.append("halb")

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for i in range(300):
        with TinyDB(path, storage=AtomicJSONStorage) as db:
            db.update({"Gesamtverbrauch": float(i)})
    stop.set()
    t.join(timeout=5)

    check("kein Leser sah eine halbe Datei", torn, [])
    check("keine .tmp-Reste",
          [f for f in os.listdir(tmp) if f.endswith(".tmp")], [])


def test_quarantine_instead_of_delete():
    section("G · Beschädigte DB wird beiseitegelegt, nicht gelöscht")
    from fetch_utils import quarantine_corrupt_db

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "meter_db.json")

    with open(path, "w") as f:
        json.dump({"_default": {"1": {"Gesamtverbrauch": 1.0}}}, f)
    check("gesunde Datei bleibt unangetastet", quarantine_corrupt_db(path), False)
    check("Datei existiert noch", os.path.isfile(path), True)

    with open(path, "w") as f:
        f.write("{ kaputt")
    check("beschädigte Datei wird verschoben", quarantine_corrupt_db(path), True)
    check("Original ist weg", os.path.isfile(path), False)
    saved = [f for f in os.listdir(tmp) if ".corrupt-" in f]
    check("Inhalt bleibt für die Fehlersuche erhalten", len(saved), 1)

    check("fehlende Datei ist kein Fehler", quarantine_corrupt_db(path), False)


def test_overflow_escape():
    section("G · Ausweg aus dem Rückgang-Schutz")
    from fetch_utils import value_allows_update
    check("normaler Rückgang bleibt blockiert",
          value_allows_update("Gesamtverbrauch", 11000, 15418), False)
    check("Registerüberlauf wird übernommen",
          value_allows_update("Gesamtverbrauch", 0.005, 16777.2), True)
    check("kein Überlauf bei kleinem Altwert",
          value_allows_update("Gesamtverbrauch", 0.005, 15418), False)

    # Nach einem Zählertausch meldet der Abruf den blockierten Rückgang,
    # damit der DataManager den Nutzer informieren kann.
    import get_lan_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_418_500, 0)
    get_lan_data.run()
    BOX["payload"] = box_payload(EPOCH + 60, 800, 12_000_000, 0)
    r = get_lan_data.run()
    check("Rückgang gemeldet", r.rejected_decrease, True)
    check("Wert unverändert", entry()["Gesamtverbrauch"], 15418.5)


def test_failure_causes():
    section("F · Fehlerursachen werden unterschieden")
    import get_lan_data
    import requests
    setup_modules()

    def unauthorized(url, **kw):
        return _Resp({}, status=401)

    get_lan_data.requests.get = unauthorized
    r = get_lan_data.run()
    check("401 wird als Auth-Problem gemeldet", r.error, get_lan_data.ERR_AUTH)

    def server_error(url, **kw):
        return _Resp({}, status=503)

    get_lan_data.requests.get = server_error
    r = get_lan_data.run()
    check("HTTP-Fehler eigene Ursache", r.error, get_lan_data.ERR_HTTP)

    def offline(url, **kw):
        raise requests.RequestException("timeout")

    get_lan_data.requests.get = offline
    r = get_lan_data.run()
    check("Timeout eigene Ursache", r.error, get_lan_data.ERR_UNREACHABLE)
    get_lan_data.requests.get = _fake_get


def test_tariff_status_handling():
    section("F · Tarif-Abruf unterscheidet die Statuscodes")
    import get_tariff_data
    import requests

    tmp = tempfile.mkdtemp()
    env, data = os.path.join(tmp, "env"), os.path.join(tmp, "data")
    os.makedirs(env)
    os.makedirs(data)
    with open(os.path.join(env, "WebToken.env"), "w") as f:
        f.write("ACCESS_TOKEN=abc\n")
    get_tariff_data.ENV_DIR, get_tariff_data.DATA_DIR = env, data
    get_tariff_data.DB_PATH = os.path.join(data, "tariff_db.json")

    class R:
        def __init__(self, code, payload=None):
            self.status_code, self._p = code, payload

        def json(self):
            if self._p is None:
                raise ValueError("no json")
            return self._p

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.RequestException("%d" % self.status_code)

    def serve(code, payload=None):
        get_tariff_data.requests.get = lambda url, **kw: R(code, payload)

    serve(501)
    check("501 wird abgefangen (kein Tarif gebucht)", get_tariff_data.run(), False)
    check("keine Datei geschrieben", os.path.isfile(get_tariff_data.DB_PATH), False)

    serve(403)
    check("403 wird abgefangen (Token)", get_tariff_data.run(), False)

    serve(500)
    check("echter Serverfehler bleibt Fehler", get_tariff_data.run(), False)

    serve(200, None)
    check("200 mit kaputtem JSON stürzt nicht ab", get_tariff_data.run(), False)

    serve(200, {"variantKey": "EV_103_V1"})
    check("200 wird gespeichert", get_tariff_data.run(), True)
    check("Datei vorhanden", os.path.isfile(get_tariff_data.DB_PATH), True)
    check("kein .tmp-Rest",
          [f for f in os.listdir(data) if f.endswith(".tmp")], [])


def test_brutto_db_guard():
    section("F · Leere Brutto-Preisdatei wird übersprungen")
    _stub_homeassistant()
    import types as _t
    pkg = _t.ModuleType("iona")
    pkg.__path__ = [REPO]
    sys.modules["iona"] = pkg
    from iona.data_manager import _brutto_db_usable, _DATA_DIR

    path = os.path.join(_DATA_DIR, "spotpreise_brutto_db.json")
    backup = path + ".testbackup"
    had = os.path.isfile(path)
    if had:
        os.replace(path, backup)
    try:
        check("fehlende Datei -> nicht nutzbar", _brutto_db_usable(), False)
        open(path, "w").close()
        check("0-Byte-Datei -> nicht nutzbar", _brutto_db_usable(), False)
        with open(path, "w") as f:
            json.dump({"_default": {}}, f)
        check("Datei mit Inhalt -> nutzbar", _brutto_db_usable(), True)
    finally:
        if os.path.isfile(path):
            os.remove(path)
        if had:
            os.replace(backup, path)


# --------------------------------------------------------------------------
#  Teil H – Box antwortet, liefert aber keine Momentanleistung (Issue #2, Sven)
# --------------------------------------------------------------------------

def test_box_without_power():
    section("H · Box meldet power=0, Zähler läuft – Cloud ergänzt nur die Leistung")
    import get_lan_data, get_web_data
    setup_modules()

    # Gemessen an Svens Box: import läuft (~200 W), power.now.value = 0.
    BOX["payload"] = box_payload(EPOCH, 0, 21_475_795, 482_456)
    r = get_lan_data.run()
    check("LAN meldet fehlende Leistung", r.power_missing, True)
    check("LAN hat geschrieben", r.written, ("Gesamtverbrauch", "Gesamteinspeisung"))
    check("kein Momentanleistung-Key", "Momentanleistung" in entry(), False)

    BOX["payload"] = box_payload(EPOCH + 300, 0, 21_475_812, 482_456)
    r = get_lan_data.run()
    check("Zählerstand läuft weiter", entry()["Gesamtverbrauch"], 21475.812)
    check("Leistung fehlt weiterhin", r.power_missing, True)

    # Bisheriges Verhalten bleibt: solange LAN Leistung liefern KÖNNTE,
    # schreibt die Cloud sie nicht (lan_has_power ist per Default True).
    CLOUD["payload"] = cloud_payload("2026-09-14T18:04:00+02:00", 210, 21_475_700)
    r = get_web_data.run(lan_alive=True)
    check("Default: Cloud schreibt keine Leistung", "Momentanleistung" in entry(), False)
    check("Default: nichts geschrieben", r.written, ())

    # Der Fix: LAN lebt, liefert aber keine Leistung → Cloud ergänzt sie.
    r = get_web_data.run(lan_alive=True, lan_has_power=False)
    check("Cloud ergänzt die Momentanleistung", entry()["Momentanleistung"], 210)
    check("nur die Leistung geschrieben", r.written, ("Momentanleistung",))
    check("Zählerstand bleibt der (höhere) LAN-Wert",
          entry()["Gesamtverbrauch"], 21475.812)
    check("Datenquelle bleibt LAN", entry()["source"], "LAN")
    check("Einspeisung unangetastet", entry()["Gesamteinspeisung"], 482.456)

    # Cloud-Wert unverändert → nichts zu schreiben, kein Fehler
    r = get_web_data.run(lan_alive=True, lan_has_power=False)
    check("gleicher Cloud-Wert schreibt nichts", r.updated, False)

    # Box liefert wieder Leistung → LAN gewinnt sofort (Stempel ist jünger)
    BOX["payload"] = box_payload(EPOCH + 600, 235, 21_475_830, 482_456)
    r = get_lan_data.run()
    check("LAN-Leistung verdrängt Cloud-Wert", entry()["Momentanleistung"], 235)
    check("power_missing wieder False", r.power_missing, False)
    check("Leistung in written", "Momentanleistung" in r.written, True)

    # Und ab jetzt wieder gesperrt für die Cloud
    CLOUD["payload"] = cloud_payload("2026-09-14T18:12:00+02:00", 190, 21_475_700)
    get_web_data.run(lan_alive=True, lan_has_power=True)
    check("Cloud überschreibt Live-Wert nicht", entry()["Momentanleistung"], 235)


def test_web_written_reports_fields():
    section("H · written unterscheidet Zählerstand-Korrektur von Leistungs-Ergänzung")
    import get_lan_data, get_web_data
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 800, 15_418_500, 0)
    get_lan_data.run()
    CLOUD["payload"] = cloud_payload("2026-09-14T18:20:00+02:00", 300, 15_419_000)
    r = get_web_data.run(lan_alive=True)
    check("Zählerstand-Korrektur: written", r.written, ("Gesamtverbrauch",))
    CLOUD["payload"] = cloud_payload("2026-09-14T18:25:00+02:00", 310, 15_419_100)
    r = get_web_data.run(lan_alive=False)
    check("Übernahme: beide Felder", r.written, ("Gesamtverbrauch", "Momentanleistung"))
    check("Übernahme: source WEB", entry()["source"], "WEB")


class _Hass:
    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


def _manager(dm):
    mgr = dm.IonaDataManager(_Hass())
    mgr._max_lan_silence = 60
    return mgr


def test_datamanager_power_missing():
    section("H · DataManager: Leistung fehlt → Karenz, Zustand, Meldung, Cloud-Aufruf")
    _stub_homeassistant()
    import asyncio, time as _t
    pkg = types.ModuleType("iona")
    pkg.__path__ = [REPO]
    sys.modules["iona"] = pkg
    import iona.data_manager as dm
    from iona.const import MAX_POWER_MISSING_AGE, LAN_NO_UPDATE_GRACE
    from fetch_utils import FetchResult

    notes = {"created": [], "dismissed": []}
    dm.pn_create = lambda hass, msg, title="", notification_id="": notes["created"].append(notification_id)
    dm.pn_dismiss = lambda hass, nid: notes["dismissed"].append(nid)
    dm.env_file_exists = lambda p: True

    lan_calls = {"result": None}
    web_calls = {"kwargs": [], "result": None}
    lan_mod = types.ModuleType("iona.app.get_lan_data")
    lan_mod.run = lambda: lan_calls["result"]
    web_mod = types.ModuleType("iona.app.get_web_data")

    def _web_run(**kw):
        web_calls["kwargs"].append(kw)
        return web_calls["result"]
    web_mod.run = _web_run
    sys.modules["iona.app.get_lan_data"] = lan_mod
    sys.modules["iona.app.get_web_data"] = web_mod

    db = os.path.join(dm._DATA_DIR, "meter_db.json")
    backup = db + ".testbackup"
    had = os.path.isfile(db)
    if had:
        os.replace(db, backup)

    def write_db(minutes_ago):
        os.makedirs(dm._DATA_DIR, exist_ok=True)
        e = {"device_id": "Stromzaehler", "source": "LAN", "Gesamtverbrauch": 1.0,
             "Gesamtverbrauch_timestamp":
                 (datetime.now(TZ) - timedelta(minutes=minutes_ago)).isoformat()}
        with open(db, "w") as f:
            json.dump({"_default": {"1": e}}, f)

    run = asyncio.run
    try:
        # --- Gesunde Anlage: nichts ändert sich -----------------------------
        mgr = _manager(dm)
        write_db(0)
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          written=("Gesamtverbrauch", "Momentanleistung"))
        run(mgr._task_lan_data())
        check("gesund: Zustand LAN aktuell", mgr._meter_state, "LAN aktuell")
        check("gesund: kein Tracker", mgr._lan_power_missing_since, None)
        run(mgr._task_web_data())
        check("gesund: Cloud nicht aufgerufen", web_calls["kwargs"], [])
        check("gesund: keine Meldung", notes["created"], [])

        # --- Einzelner 0-W-Moment (PV): löst nichts aus ---------------------
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          power_missing=True, written=("Gesamtverbrauch",))
        run(mgr._task_lan_data())
        check("kurz ohne Leistung: Tracker gesetzt",
              mgr._lan_power_missing_since is not None, True)
        check("kurz ohne Leistung: Zustand bleibt LAN aktuell",
              mgr._meter_state, "LAN aktuell")
        run(mgr._task_web_data())
        check("kurz ohne Leistung: Cloud nicht aufgerufen", web_calls["kwargs"], [])
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          written=("Gesamtverbrauch", "Momentanleistung"))
        run(mgr._task_lan_data())
        check("Leistung zurück: Tracker gelöscht", mgr._lan_power_missing_since, None)
        check("Leistung zurück: keine Meldung", notes["created"], [])

        # --- Svens Fall: Karenz abgelaufen ----------------------------------
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          power_missing=True, written=("Gesamtverbrauch",))
        run(mgr._task_lan_data())
        mgr._lan_power_missing_since -= MAX_POWER_MISSING_AGE + 1
        run(mgr._task_lan_data())
        check("Karenz abgelaufen: Zustand", mgr._meter_state, "LAN ohne Momentanleistung")
        check("Karenz abgelaufen: Meldung genau einmal",
              notes["created"], [dm._NOTIFY_POWER_MISSING])
        run(mgr._task_lan_data())
        check("weiterer Abruf: keine zweite Meldung",
              notes["created"], [dm._NOTIFY_POWER_MISSING])

        web_calls["result"] = FetchResult(True, updated=True, source="WEB",
                                          written=("Momentanleistung",))
        mgr._web_last_run = None
        run(mgr._task_web_data())
        check("Cloud aufgerufen mit lan_alive=True, lan_has_power=False",
              web_calls["kwargs"], [{"lan_alive": True, "lan_has_power": False}])
        check("nur Leistung ergänzt: Zustand bleibt",
              mgr._meter_state, "LAN ohne Momentanleistung")
        check("nur Leistung ergänzt: KEINE Zählerstand-Meldung",
              mgr._meter_stale_notified, False)

        # Cloud hat denselben Wert → nichts geschrieben, Zustand bleibt trotzdem
        web_calls["result"] = FetchResult(True, updated=False, source="WEB")
        mgr._web_last_run = None
        run(mgr._task_web_data())
        check("Cloud ohne Neues: Zustand bleibt",
              mgr._meter_state, "LAN ohne Momentanleistung")

        # Box liefert wieder Leistung → Meldung widerrufen, Zustand zurück
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          written=("Gesamtverbrauch", "Momentanleistung"))
        run(mgr._task_lan_data())
        check("Leistung zurück: Meldung widerrufen",
              notes["dismissed"], [dm._NOTIFY_POWER_MISSING])
        check("Leistung zurück: Zustand LAN aktuell", mgr._meter_state, "LAN aktuell")

        # --- Stehender Zählerstand meldet weiterhin wie bisher --------------
        write_db(8 * 60)
        web_calls["kwargs"].clear()
        web_calls["result"] = FetchResult(True, updated=True, source="WEB",
                                          written=("Gesamtverbrauch",))
        mgr._web_last_run = None
        run(mgr._task_web_data())
        check("Zählerstand steht: Cloud mit lan_has_power=True",
              web_calls["kwargs"], [{"lan_alive": True, "lan_has_power": True}])
        check("Zählerstand steht: Zustand", mgr._meter_state, "LAN mit veralteten Zählerständen")
        check("Zählerstand steht: Meldung", mgr._meter_stale_notified, True)

        # --- LAN stumm: Übernahme unverändert -------------------------------
        mgr._lan_last_success = _t.monotonic() - 120
        web_calls["kwargs"].clear()
        web_calls["result"] = FetchResult(True, updated=True, source="WEB",
                                          written=("Gesamtverbrauch", "Momentanleistung"))
        mgr._web_last_run = None
        run(mgr._task_web_data())
        check("LAN stumm: Cloud mit lan_alive=False",
              web_calls["kwargs"][0]["lan_alive"], False)
        check("LAN stumm: Zustand WEB aktuell", mgr._meter_state, "WEB aktuell")

        # --- Karenz für "LAN ohne neue Messwerte" ---------------------------
        mgr = _manager(dm)
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          written=("Gesamtverbrauch", "Momentanleistung"))
        run(mgr._task_lan_data())
        lan_calls["result"] = FetchResult(True, updated=False, source="LAN")
        for _ in range(3):
            run(mgr._task_lan_data())
        check("konstante Last: Zustand bleibt LAN aktuell", mgr._meter_state, "LAN aktuell")
        mgr._lan_no_update_since -= LAN_NO_UPDATE_GRACE + 1
        run(mgr._task_lan_data())
        check("nach Karenz: LAN ohne neue Messwerte",
              mgr._meter_state, "LAN ohne neue Messwerte")
        lan_calls["result"] = FetchResult(True, updated=True, source="LAN",
                                          written=("Momentanleistung",))
        run(mgr._task_lan_data())
        check("neuer Wert: sofort wieder LAN aktuell", mgr._meter_state, "LAN aktuell")
        check("neuer Wert: Karenz zurückgesetzt", mgr._lan_no_update_since, None)
    finally:
        if os.path.isfile(db):
            os.remove(db)
        if had:
            os.replace(backup, db)
        for name in ("iona.app.get_lan_data", "iona.app.get_web_data"):
            sys.modules.pop(name, None)


def test_accept_decrease():
    section("I · Zählerstand übernehmen (manuell bestätigter Rückgang)")
    import get_lan_data
    EP = EPOCH + 10_000

    # Zählertausch: Bezug UND Einspeisung fallen gemeinsam
    setup_modules()
    BOX["payload"] = box_payload(EP, 800, 15_418_500, 9_615_558)
    get_lan_data.run()
    BOX["payload"] = box_payload(EP + 60, 800, 800, 300)
    r = get_lan_data.run()
    check("Tausch: ohne Bestätigung abgelehnt", r.rejected_decrease, True)
    check("Tausch: beide Register gemeldet",
          r.rejected_values,
          {"Gesamtverbrauch": (15418.5, 0.8), "Gesamteinspeisung": (9615.558, 0.3)})
    check("Tausch: Werte unverändert",
          (entry()["Gesamtverbrauch"], entry()["Gesamteinspeisung"]), (15418.5, 9615.558))
    BOX["payload"] = box_payload(EP + 120, 800, 800, 300)
    r = get_lan_data.run(accept_decrease=True)
    check("Tausch: beide übernommen",
          (entry()["Gesamtverbrauch"], entry()["Gesamteinspeisung"]), (0.8, 0.3))
    check("Tausch: kein Rückgang mehr gemeldet", r.rejected_decrease, False)
    check("Tausch: geschrieben",
          set(r.written) >= {"Gesamtverbrauch", "Gesamteinspeisung"}, True)
    BOX["payload"] = box_payload(EP + 180, 800, 900, 310)
    r = get_lan_data.run()
    check("Tausch: danach normaler Betrieb", entry()["Gesamtverbrauch"], 0.9)

    # Marcus' Fall: Bezug läuft weiter, nur die Einspeisung ist gesunken
    setup_modules()
    BOX["payload"] = box_payload(EP, 800, 17_270_000, 9_615_558)
    get_lan_data.run()
    BOX["payload"] = box_payload(EP + 60, 800, 17_274_000, 9_454_200)
    r = get_lan_data.run()
    check("nur Einspeisung abgelehnt", list(r.rejected_values), ["Gesamteinspeisung"])
    check("Bezug läuft normal weiter", entry()["Gesamtverbrauch"], 17274.0)
    BOX["payload"] = box_payload(EP + 120, 800, 17_275_000, 9_454_200)
    r = get_lan_data.run(accept_decrease=True)
    check("Einspeisung übernommen", entry()["Gesamteinspeisung"], 9454.2)
    check("Bezug normal geschrieben", entry()["Gesamtverbrauch"], 17275.0)

    # Ohne Rückgang ändert das Flag nichts
    BOX["payload"] = box_payload(EP + 180, 800, 17_276_000, 9_454_300)
    r = get_lan_data.run(accept_decrease=True)
    check("ohne Rückgang: normal geschrieben",
          (entry()["Gesamtverbrauch"], entry()["Gesamteinspeisung"]), (17276.0, 9454.3))

    # Auch mit Flag: ein älterer Zeitstempel bleibt verworfen
    BOX["payload"] = box_payload(EP - 3600, 800, 17_000_000, 9_000_000)
    r = get_lan_data.run(accept_decrease=True)
    check("älterer Zeitstempel: nichts übernommen",
          (entry()["Gesamtverbrauch"], entry()["Gesamteinspeisung"]), (17276.0, 9454.3))


def test_datamanager_accept_meter():
    section("I · DataManager: Übernahme nur bei aktiver Meldung")
    _stub_homeassistant()
    import asyncio, time as _t
    pkg = types.ModuleType("iona")
    pkg.__path__ = [REPO]
    sys.modules["iona"] = pkg
    import iona.data_manager as dm
    from fetch_utils import FetchResult

    notes = {"created": [], "dismissed": [], "text": []}

    def _create(hass, msg, title="", notification_id=""):
        notes["created"].append(notification_id)
        notes["text"].append(msg)
    dm.pn_create = _create
    dm.pn_dismiss = lambda hass, nid: notes["dismissed"].append(nid)
    dm.env_file_exists = lambda p: True

    calls = {"kwargs": [], "result": None}
    lan_mod = types.ModuleType("iona.app.get_lan_data")

    def _lan_run(**kw):
        calls["kwargs"].append(kw)
        return calls["result"]
    lan_mod.run = _lan_run
    sys.modules["iona.app.get_lan_data"] = lan_mod

    marcus = {"Gesamteinspeisung": (9615.558, 9454.2)}
    tausch = {"Gesamtverbrauch": (15418.5, 0.8), "Gesamteinspeisung": (9615.558, 0.3)}
    run = asyncio.run
    try:
        text = dm.describe_meter_standoff(marcus)
        check("Text: Werte deutsch formatiert",
              "9.615,558 kWh" in text and "9.454,200 kWh" in text, True)
        check("Text: kleiner Rückgang → negative Buchung", "−161,358 kWh" in text, True)
        check("Text: Tausch → neuer Zyklus",
              dm.describe_meter_standoff(tausch).count("neuen Zählerzyklus"), 2)

        mgr = _manager(dm)
        calls["result"] = FetchResult(True, updated=False, source="LAN",
                                      rejected_decrease=True, rejected_values=tausch)
        run(mgr._task_lan_data())
        check("frische Ablehnung: keine Option", mgr.meter_standoff(), {})
        check("frische Ablehnung: Übernahme verweigert",
              run(mgr.async_accept_meter_decrease()), [])
        check("frische Ablehnung: Box nicht mit Flag gefragt",
              [k for k in calls["kwargs"] if k], [])

        mgr._decrease_rejected_since -= dm._METER_STANDOFF_SECONDS + 1
        run(mgr._task_lan_data())
        check("nach 6 h: Meldung", notes["created"], [dm._NOTIFY_METER_STANDOFF])
        check("Meldung nennt beide Register",
              "Bezug" in notes["text"][0] and "Einspeisung" in notes["text"][0], True)
        check("Meldung verweist auf Konfigurieren",
              "Zählerstand übernehmen" in notes["text"][0], True)
        check("nach 6 h: Option sichtbar", mgr.meter_standoff(), tausch)

        calls["kwargs"].clear()
        calls["result"] = None
        check("Box antwortet nicht → None",
              run(mgr.async_accept_meter_decrease()), None)
        check("Box antwortet nicht: Meldung bleibt", mgr.meter_standoff(), tausch)

        calls["kwargs"].clear()
        calls["result"] = FetchResult(
            True, updated=True, source="LAN",
            written=("Gesamtverbrauch", "Gesamteinspeisung", "Momentanleistung"))
        check("Übernahme liefert beide Register",
              run(mgr.async_accept_meter_decrease()),
              ["Gesamtverbrauch", "Gesamteinspeisung"])
        check("Box mit accept_decrease gefragt",
              calls["kwargs"], [{"accept_decrease": True}])
        check("Meldung geschlossen",
              notes["dismissed"], [dm._NOTIFY_METER_STANDOFF])
        check("Option verschwunden", mgr.meter_standoff(), {})
    finally:
        sys.modules.pop("iona.app.get_lan_data", None)


# --------------------------------------------------------------------------
#  Teil J – 0 W ist ein Messwert, wenn kein Strom fließt (Issue #6, Tom)
# --------------------------------------------------------------------------

def test_zero_power_with_idle_meter():
    section("J · PV deckt alles: 0 W wird geschrieben, keine Fehlmeldung")
    import get_lan_data
    setup_modules()

    # Vorlauf: Haus bezieht 1200 W aus dem Netz.
    BOX["payload"] = box_payload(EPOCH, 1200, 18_504_718, 482_456)
    get_lan_data.run()
    check("Bezug: Leistung geschrieben", entry()["Momentanleistung"], 1200)

    # PV und Speicher übernehmen: Box meldet 0 W, das Importregister steht.
    # Direkt im Moment des Wechsels ist der Zählerstand noch frisch – die 0
    # bleibt so lange draußen, wie eine Last über 50 W noch möglich wäre.
    BOX["payload"] = box_payload(EPOCH + 30, 0, 18_504_718, 482_456)
    r = get_lan_data.run()
    check("Übergang: 0 W noch nicht übernommen", entry()["Momentanleistung"], 1200)
    check("Übergang: gilt als fehlend", r.power_missing, True)

    # Nach 72 s steht fest: unter 50 W. Jetzt ist die 0 ein Messwert.
    BOX["payload"] = box_payload(EPOCH + 80, 0, 18_504_718, 482_456)
    r = get_lan_data.run()
    check("Autarkbetrieb: 0 W übernommen", entry()["Momentanleistung"], 0)
    check("Autarkbetrieb: nicht als fehlend gemeldet", r.power_missing, False)
    check("0 W steht in written", "Momentanleistung" in r.written, True)
    check("Zählerstand unberührt", entry()["Gesamtverbrauch"], 18504.718)
    check("Datenquelle bleibt LAN", entry()["source"], "LAN")

    # Weiter autark: unveränderte 0 schreibt nichts, meldet aber auch nichts.
    BOX["payload"] = box_payload(EPOCH + 200, 0, 18_504_718, 482_456)
    r = get_lan_data.run()
    check("gleiche 0 schreibt nichts", r.updated, False)
    check("gleiche 0 bleibt gültig", r.power_missing, False)
    check("Wert weiterhin 0", entry()["Momentanleistung"], 0)

    # PV-Überschuss: Einspeisung läuft, Bezug steht – 0 W bleibt gültig.
    BOX["payload"] = box_payload(EPOCH + 300, 0, 18_504_718, 482_912)
    r = get_lan_data.run()
    check("Einspeisung läuft: 0 W bleibt gültig", r.power_missing, False)
    check("Einspeisung geschrieben", entry()["Gesamteinspeisung"], 482.912)

    # Netzbezug kehrt zurück.
    BOX["payload"] = box_payload(EPOCH + 400, 640, 18_504_740, 482_912)
    r = get_lan_data.run()
    check("Bezug zurück: Leistung übernommen", entry()["Momentanleistung"], 640)
    check("Bezug zurück: nichts fehlt", r.power_missing, False)


def test_zero_power_with_running_meter():
    section("J · Zähler läuft trotz 0 W: bleibt ein Fehler (Issue #2 bleibt gefixt)")
    import get_lan_data
    setup_modules()

    # Svens Box: Register klettert mit ~200 W, Leistung meldet 0.
    BOX["payload"] = box_payload(EPOCH, 0, 21_475_795, 0)
    r = get_lan_data.run()
    check("erster Abruf: 0 verworfen (kein Vergleichswert)", r.power_missing, True)
    check("kein Leistungs-Key angelegt", "Momentanleistung" in entry(), False)

    # 17 Wh in 316 s ≈ 194 W – gemessen an der realen Box.
    BOX["payload"] = box_payload(EPOCH + 316, 0, 21_475_812, 0)
    r = get_lan_data.run()
    check("laufender Zähler: 0 bleibt verworfen", r.power_missing, True)
    check("weiterhin kein Leistungswert", "Momentanleistung" in entry(), False)

    # Auch der schnelle Takt der echten Abfrage (alle 5 s) entlastet nicht:
    # zwischen zwei Wattstunden liegen bei 194 W nur ~19 s.
    for offset in (321, 326, 331):
        BOX["payload"] = box_payload(EPOCH + offset, 0, 21_475_812, 0)
        r = get_lan_data.run()
    check("5-s-Takt entlastet nicht", r.power_missing, True)

    # Grenzfall direkt an der Schwelle: 1 Wh in 60 s = 60 W → noch zu viel.
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 500, 10_000_000, 0)
    get_lan_data.run()
    BOX["payload"] = box_payload(EPOCH + 60, 0, 10_000_001, 0)
    r = get_lan_data.run()
    check("60 W: 0 verworfen", r.power_missing, True)

    # 1 Wh in 120 s = 30 W → Bagatelle, die 0 gilt.
    setup_modules()
    BOX["payload"] = box_payload(EPOCH, 500, 10_000_000, 0)
    get_lan_data.run()
    BOX["payload"] = box_payload(EPOCH + 120, 0, 10_000_001, 0)
    r = get_lan_data.run()
    check("30 W: 0 übernommen", r.power_missing, False)
    check("30 W: Wert ist 0", entry()["Momentanleistung"], 0)


def test_import_load_watt():
    section("J · Lastabschätzung aus der Registerbewegung")
    from get_lan_data import _import_load_watt

    def e(value, ts):
        return {"Gesamtverbrauch": value, "Gesamtverbrauch_timestamp": ts}

    t0 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=TZ).isoformat()
    t60 = datetime(2026, 12, 31, 12, 1, 0, tzinfo=TZ).isoformat()
    t120 = datetime(2026, 12, 31, 12, 2, 0, tzinfo=TZ).isoformat()

    check("1 Wh in 60 s = 60 W",
          round(_import_load_watt(e(100.0, t0), 100.001, t60)), 60)
    check("Stillstand 60 s → höchstens 60 W",
          round(_import_load_watt(e(100.0, t0), 100.0, t60)), 60)
    check("Stillstand 120 s → höchstens 30 W",
          round(_import_load_watt(e(100.0, t0), 100.0, t120)), 30)
    check("kein gespeicherter Zählerstand → unbeurteilbar",
          _import_load_watt({}, 100.0, t60), None)
    check("Box ohne Zählerstand → unbeurteilbar",
          _import_load_watt(e(100.0, t0), None, t60), None)
    check("kein Zeitstempel → unbeurteilbar",
          _import_load_watt(e(100.0, None), 100.0, t60), None)
    check("Zeitstempel rückwärts → unbeurteilbar",
          _import_load_watt(e(100.0, t60), 100.0, t0), None)
    check("gleicher Zeitstempel → unbeurteilbar",
          _import_load_watt(e(100.0, t0), 100.0, t0), None)
    check("gemischte Zeitzonen → unbeurteilbar",
          _import_load_watt(e(100.0, "2026-12-31T12:00:00"), 100.0, t60), None)
    check("gesunkener Zählerstand wie Stillstand",
          round(_import_load_watt(e(100.0, t0), 99.0, t60)), 60)


def test_zero_power_datamanager():
    section("J · DataManager: gültige 0 W löst keine Meldung und keinen Cloud-Abruf aus")
    _stub_homeassistant()
    import asyncio
    pkg = types.ModuleType("iona")
    pkg.__path__ = [REPO]
    sys.modules["iona"] = pkg
    import iona.data_manager as dm
    from fetch_utils import FetchResult

    notes = {"created": [], "dismissed": []}
    dm.pn_create = lambda hass, msg, title="", notification_id="": notes["created"].append(notification_id)
    dm.pn_dismiss = lambda hass, nid: notes["dismissed"].append(nid)

    mgr = _manager(dm)

    # Box liefert eine gültige 0 → power_missing bleibt False, also kein
    # Karenz-Zähler, keine Meldung, kein Zustandswechsel.
    for _ in range(5):
        missing = mgr._track_lan_power(FetchResult(True, power_missing=False).power_missing)
    check("gültige 0: nicht als fehlend geführt", missing, False)
    check("gültige 0: keine Meldung", notes["created"], [])
    check("gültige 0: keine Karenz gestartet", mgr._lan_power_missing_since, None)
    return asyncio and None


def main():
    test_value_guard()
    test_no_key_ever_removed()
    test_backup_survives_hacs_update()
    test_frozen_box_is_visible()
    test_web_does_not_steal_power()
    test_web_takes_over_when_lan_silent()
    test_web_cannot_lower_counter()
    test_lan_unreachable()
    test_datamanager_signals()
    test_atomic_storage()
    test_quarantine_instead_of_delete()
    test_overflow_escape()
    test_failure_causes()
    test_tariff_status_handling()
    test_brutto_db_guard()
    test_box_without_power()
    test_web_written_reports_fields()
    test_datamanager_power_missing()
    test_accept_decrease()
    test_datamanager_accept_meter()
    test_import_load_watt()
    test_zero_power_with_idle_meter()
    test_zero_power_with_running_meter()
    test_zero_power_datamanager()

    print()
    if _FAILS:
        print(f"{len(_FAILS)} FEHLER:")
        for f in _FAILS:
            print("  -", f)
        return 1
    print("Alle Fälle bestanden.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

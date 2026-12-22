from dashboard_battery import load_battery_data, load_battery_soc
from dashboard_miner_status import load_miner_status_details, load_miner_status_map
from miner_flow_data import build_flow_response, compute_aktueller_verbrauch_kw
from flask import Flask, request, render_template, redirect, url_for, session, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from urllib.parse import quote
import json, os, subprocess, socket, threading

app = Flask(__name__)
app.secret_key = 'supersecretkey'
# Templates ohne Dienst-Neustart neu laden (sonst bleiben Drag/UI-Fixes unsichtbar)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True

try:
    from ram_cache import setup_runtime_dirs

    setup_runtime_dirs(os.path.dirname(os.path.abspath(__file__)))
except Exception:
    pass

try:
    import einmal_clone

    einmal_clone.register(app)
except ImportError:
    # Fehlt bewusst auf anderen Pis (Update-Hochladen überspringt einmal_clone.py).
    pass


def _wants_json() -> bool:
    if request.form.get("_ajax") == "1":
        return True
    if request.headers.get("X-Requested-With") == "fetch":
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and best is not None


def _action_response(
    message: str,
    *,
    ok: bool = True,
    redirect_to: str = "/",
    extra: dict | None = None,
):
    if _wants_json():
        payload = {"ok": ok, "message": message}
        if extra:
            payload.update(extra)
        return jsonify(payload), (200 if ok else 400)
    if message:
        sep = "&" if "?" in redirect_to else "?"
        return redirect(f"{redirect_to}{sep}hinweis={quote(message)}")
    return redirect(redirect_to)

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
MINER_FILE = os.path.join(_BACKEND_DIR, 'miners.json')
HA_DEVICES_FILE = os.path.join(_BACKEND_DIR, 'ha_devices.json')
SETTINGS_FILE = os.path.join(_BACKEND_DIR, 'dashboard_settings.json')
ZIELORDNER = os.path.join(_BACKEND_DIR, "shared_settings")

def load_settings():
    settings = {
        "avg_minutes": 45,
        "current_kw": "n/a",
        "avg_kw": "n/a",
        "smartmeter_url": "",
        "login_username": "admin",
        "login_password": "",
    }

    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r") as f:
                settings.update(json.load(f))
        except Exception:
            pass

    try:
        with open(os.path.join(ZIELORDNER, "smartmeter_url.txt"), "r") as f:
            settings["smartmeter_url"] = f.read().strip()
    except Exception:
        pass

    return settings


def save_settings(settings):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(settings, f, indent=4)


def _dashboard_actor() -> dict:
    settings = load_settings()
    return {
        "source": "dashboard",
        "username": session.get("username") or settings.get("login_username") or "Dashboard",
    }

@app.route('/')
def index():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from control_algorithm.config import load_config, sort_ha_devices_by_priority, sort_miners_by_priority

    algo_config = load_config()
    with open(MINER_FILE) as f:
        miners = sort_miners_by_priority(json.load(f), algo_config)
    settings = load_settings()
    settings["grid_kw"] = _read_em_file("energy_value.txt")
    settings["avg_kw"] = _read_em_file("energy_avg.txt")
    bat = load_battery_data()
    settings["current_kw"] = (
        compute_aktueller_verbrauch_kw(os.path.dirname(__file__), bat.get("power_kw"))
        or "n/a"
    )
    battery_soc = load_battery_soc()
    miner_status = load_miner_status_map()
    try:
        from device_registry import get_ha_device_status_map, load_ha_devices_raw

        ha_devices = load_ha_devices_raw()
        ha_devices = sort_ha_devices_by_priority(ha_devices, algo_config)
        ha_status = get_ha_device_status_map()
    except Exception:
        ha_devices = []
        ha_status = {}
    try:
        from device_registry import get_gpio_status_map, load_gpio_pins_raw

        gpio_pins = load_gpio_pins_raw()
        pri = {
            str(d.get("ip") or ""): d.get("priority", 5)
            for d in (algo_config.get("devices") or [])
        }
        gpio_pins = sorted(
            gpio_pins,
            key=lambda g: (
                -float(pri.get(str(g.get("id") or ""), g.get("priority") or 5) or 5),
                int(g.get("pin") or 0),
            ),
        )
        gpio_status = get_gpio_status_map()
    except Exception:
        gpio_pins = []
        gpio_status = {}
    try:
        from ha_entity_mapping import get_visibility, load_config as load_ha_mapping

        energy_visibility = get_visibility(load_ha_mapping())
    except Exception:
        energy_visibility = {
            "pv": True,
            "hydro": True,
            "grid": True,
            "haus": True,
            "betrieb": True,
            "battery": True,
        }
    try:
        from ip_recovery import list_pending_recovery

        recovery_pending = list_pending_recovery()
    except Exception:
        recovery_pending = []
    monatsspitze = _dashboard_monatsspitze()
    return render_template(
        'dashboard.html',
        miners=miners,
        ha_devices=ha_devices,
        ha_status=ha_status,
        gpio_pins=gpio_pins,
        gpio_status=gpio_status,
        settings=settings,
        battery_soc=battery_soc,
        miner_status=miner_status,
        energy_visibility=energy_visibility,
        recovery_pending=recovery_pending,
        message=request.args.get('message'),
        monatsspitze=monatsspitze,
        monatsspitze_kw=monatsspitze["text"],
        monatsspitze_label=monatsspitze["label"],
    )

def _password_ok(stored, given):
    if not stored:
        return False
    given = given or ""
    if isinstance(stored, str) and stored.startswith(("pbkdf2:", "scrypt:")):
        try:
            return bool(check_password_hash(stored, given))
        except Exception:
            return False
    return given == stored


def _hash_password(password: str) -> str:
    # Werkzeug 3.1 im venv: Methode inklusive Iterationen, damit check_password_hash
    # genau denselben pbkdf2-Lauf prüft. Klartext-Altwert bleibt in _password_ok gültig.
    return generate_password_hash(password, method="pbkdf2:sha256:1000000")


@app.route('/login', methods=['GET', 'POST'])
def login():
    settings = load_settings()
    password_required = bool(str(settings.get("login_password") or "").strip())
    if request.method == "POST":
        if not password_required or _password_ok(
            settings.get("login_password"), request.form.get("password") or ""
        ):
            session["logged_in"] = True
            session["username"] = settings.get("login_username") or "admin"
            return redirect(url_for("index"))
    return render_template("login.html", password_required=password_required)


@app.route('/passwort-festlegen', methods=['GET', 'POST'])
def passwort_festlegen():
    settings = load_settings()
    if settings.get('login_password'):
        return redirect(url_for('login'))
    error = None
    if request.method == 'POST':
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''
        if not new_password:
            error = "Leeres Passwort wird nicht gespeichert."
        elif len(new_password) < 6:
            error = "Das Passwort muss mindestens 6 Zeichen haben."
        elif new_password != confirm_password:
            error = "Die Passwörter stimmen nicht überein."
        else:
            settings['login_password'] = _hash_password(new_password)
            save_settings(settings)
            session['logged_in'] = True
            session['username'] = settings['login_username']
            return redirect(url_for('index'))
    return render_template('passwort_festlegen.html', error=error, username=settings['login_username'])

@app.route('/settings', methods=['GET', 'POST'])
def settings():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    if request.method == 'POST':
        settings = load_settings()
        new_username = (request.form.get('new_username') or '').strip()
        if new_username:
            settings['login_username'] = new_username
        # Kontrollkästchen entfernt das Passwort. Ein leeres Feld lässt den
        # gespeicherten Hash stehen und hasht niemals einen Leerstring.
        if request.form.get('remove_password'):
            settings['login_password'] = ""
        else:
            new_password = request.form.get('new_password') or ""
            if new_password:
                settings['login_password'] = _hash_password(new_password)
        save_settings(settings)
        return redirect('/')
    return render_template('settings.html', username=load_settings().get('login_username') or '')


@app.route('/backup')
def backup_page():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    publisher = False
    try:
        from public_update import is_publisher

        publisher = bool(is_publisher())
    except Exception:
        publisher = False
    from fleet_berichte import show_backup_index

    return render_template('anlagenstand.html', show_backup_index=show_backup_index(publisher))


@app.route('/api/backup/create', methods=['POST'])
def api_backup_create():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Anmeldung fehlt."}), 401
    try:
        from anlagenstand import create_and_upload

        result = create_and_upload()
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc) or "Backup fehlgeschlagen."}), 502
    return jsonify({"ok": True, **result})


@app.route('/api/backup/restore', methods=['POST'])
def api_backup_restore():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Anmeldung fehlt."}), 401
    confirmed = request.form.get("confirm") in ("1", "true", "on")
    try:
        from anlagenstand import restore_from_code

        result = restore_from_code(request.form.get("code") or "", confirm=confirmed)
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc) or "Wiederherstellen fehlgeschlagen."}), 400
    return jsonify({"ok": True, "message": result["message"], "files": result["files"]})


@app.route('/api/backup/devices')
def api_backup_devices():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Anmeldung fehlt."}), 401
    try:
        from anlagenstand import backup_device_rows

        devices = backup_device_rows()
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc) or "Geräteliste nicht lesbar.", "devices": []}), 502
    return jsonify({"ok": True, "devices": devices})


@app.context_processor
def inject_nav_badges():
    try:
        from public_update import dashboard_status

        # Nie auf GitHub warten: sonst hängt der erste Klick auf Dashboard/Seiten
        # bis zu 20 s, wenn die öffentliche Versionsprüfung nicht erreichbar ist.
        status = dashboard_status(allow_network=False)
        return {
            "nav_update_count": int(status.get("pending_updates") or 0),
            "nav_public_update": status,
        }
    except Exception:
        return {"nav_update_count": 0, "nav_public_update": {}}


@app.route('/updates')
def updates_page():
    return render_template('updates.html', public_update=public_update_status())


def _network_info() -> dict:
    hostname = socket.gethostname()
    ipv4 = "n/a"
    iface = "n/a"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ipv4 = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            timeout=3,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            addr = parts[3].split("/", 1)[0]
            if addr == ipv4 or iface == "n/a":
                iface = parts[1]
                if addr == ipv4:
                    break
    except Exception:
        pass
    status = "Verbunden" if ipv4 not in ("n/a", "127.0.0.1") else "Lokal / unbekannt"
    return {"hostname": hostname, "ipv4": ipv4, "iface": iface, "status": status}


@app.route('/netzwerk')
def netzwerk_page():
    return render_template('netzwerk.html', network=_network_info())


@app.route('/energie')
def energie_page():
    from energie_steuerung import status

    payload = status()
    return render_template(
        "energie.html",
        settings=payload["settings"],
        soc_target_percent=payload["soc_target_percent"],
        has_pv=payload["has_pv"],
    )


@app.route('/api/energie/settings', methods=['POST'])
def api_energie_settings():
    from energie_steuerung import save_settings

    form = request.form
    saved = save_settings(
        {
            "boersentarif_besitze": form.get("boersentarif_besitze") in ("1", "true", "on"),
            "boersentarif_nutzen": form.get("boersentarif_nutzen") in ("1", "true", "on"),
            "gemeinschaft_bin_mitglied": form.get("gemeinschaft_bin_mitglied") in ("1", "true", "on"),
            "gemeinschaft_nutzen": form.get("gemeinschaft_nutzen") in ("1", "true", "on"),
            "algorithmische_planung": form.get("algorithmische_planung") in ("1", "true", "on"),
            "autopilot": form.get("autopilot") in ("1", "true", "on"),
        }
    )
    return jsonify({"ok": True, "message": "Gespeichert.", "settings": saved})


@app.route('/boersenhandel')
def boersenhandel_page():
    from bms_seite import install_caps_kw
    from boersenhandel import EXCHANGES, load_settings
    from energie_steuerung import boersenhandel_aktiv

    settings = load_settings()
    caps = install_caps_kw()
    exchanges = [
        {"id": key, "label": spec["label"], "group": spec.get("group") or "Börsen"}
        for key, spec in EXCHANGES.items()
    ]
    return render_template(
        "boersenhandel.html",
        settings=settings,
        exchanges=exchanges,
        import_cap_kw=caps["import_kw"],
        sell_cap_kw=caps["sell_kw"],
        trade_active=boersenhandel_aktiv(),
    )


@app.route('/api/boersenhandel/prices')
def api_boersenhandel_prices():
    from boersenhandel import load_settings, price_view

    settings = load_settings()
    exchange = (request.args.get("exchange") or settings["exchange"]).strip()
    range_mode = (request.args.get("range") or "24h").strip()
    try:
        payload = price_view(exchange, range_mode, settings)
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc) or "Börsenpreis nicht erreichbar."}), 502
    from energie_steuerung import boersenhandel_aktiv

    return jsonify({"ok": True, "boersenhandel_aktiv": boersenhandel_aktiv(), **payload})


@app.route('/api/boersenhandel/year')
def api_boersenhandel_year():
    from boersenhandel import year_view

    exchange = (request.args.get("exchange") or "").strip()
    year_text = (request.args.get("year") or "").strip()
    year = int(year_text) if year_text.isdigit() else None
    try:
        payload = year_view(exchange, year)
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc) or "Jahresverlauf nicht erreichbar."}), 502
    return jsonify({"ok": True, **payload})


@app.route('/api/boersenhandel/sparkline')
def api_boersenhandel_sparkline():
    from boersenhandel import sparkline

    try:
        points = sparkline()
    except Exception:
        points = []
    return jsonify({"ok": True, "points": points})


@app.route('/api/boersenhandel/settings', methods=['POST'])
def api_boersenhandel_settings():
    from boersenhandel import load_settings, save_settings

    current = load_settings()
    apply_raw = request.form.get("apply_bms")
    apply_bms = current.get("apply_bms") if apply_raw is None else apply_raw in ("1", "true", "on")
    try:
        saved = save_settings(
            (request.form.get("exchange") or current.get("exchange") or "").strip(),
            request.form.get("buy_ct_kwh") or request.form.get("lower_ct_kwh") or current.get("buy_ct_kwh") or 0,
            request.form.get("sell_ct_kwh") or current.get("sell_ct_kwh") or 25,
            apply_bms,
            buy_kw=request.form.get("buy_kw") if "buy_kw" in request.form else None,
            sell_kw=request.form.get("sell_kw") if "sell_kw" in request.form else None,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    return jsonify({"ok": True, "message": "Börse und Schwellwerte gespeichert.", **saved})


@app.route('/energiegemeinschaft')
def energiegemeinschaft_page():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    return render_template("energiegemeinschaft.html")


def _require_login():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    return None


@app.route("/add_charger", methods=["GET", "POST"])
def add_charger_page():
    denied = _require_login()
    if denied:
        return denied
    from goe_charger import add_charger, public_chargers

    if request.method == "POST":
        try:
            saved = add_charger(
                request.form.get("serial"),
                request.form.get("api_key"),
                request.form.get("host"),
                label=request.form.get("label") or "",
                note=request.form.get("note") or "",
            )
            msg = saved.get("message") or "Ladestation hinzugefügt."
            return redirect("/add_charger?message=" + quote(msg))
        except Exception as exc:
            return redirect("/add_charger?error=" + quote(str(exc)))
    return render_template(
        "add_charger.html",
        chargers=public_chargers(),
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/api/goe/test", methods=["POST"])
def api_goe_test():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Nicht angemeldet"}), 401
    from goe_charger import test_connection

    try:
        result = test_connection(
            request.form.get("serial"),
            request.form.get("api_key"),
            request.form.get("host"),
        )
        return jsonify(result)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "message": str(exc)}), 400


@app.route("/delete_charger", methods=["POST"])
def delete_charger():
    denied = _require_login()
    if denied:
        return denied
    from goe_charger import remove_charger

    try:
        remove_charger(request.form.get("serial"))
        return redirect("/add_charger?message=" + quote("Ladestation entfernt."))
    except Exception as exc:
        return redirect("/add_charger?error=" + quote(str(exc)))


@app.route("/energiegemeinschaft/ueberschussladen", methods=["GET", "POST"])
def ueberschussladen_page():
    denied = _require_login()
    if denied:
        return denied
    from goe_charger import public_chargers
    from ueberschussladen import kw_to_amp, load_settings, save_settings

    if request.method == "POST":
        try:
            save_settings(
                {
                    "enabled": request.form.get("enabled") in ("1", "true", "on"),
                    "has_car": request.form.get("has_car") in ("1", "true", "on"),
                    "charger_serial": request.form.get("charger_serial") or "",
                    "surplus_mode": request.form.get("surplus_mode") or "",
                    "max_charge_kw": request.form.get("max_charge_kw"),
                    "min_feed_w": request.form.get("min_feed_w"),
                    "pgt_w": request.form.get("pgt_w"),
                    "min_amp": request.form.get("min_amp"),
                    "psm": request.form.get("psm"),
                }
            )
            return redirect("/energiegemeinschaft/ueberschussladen?message=" + quote("Überschussladen gespeichert."))
        except Exception as exc:
            return redirect("/energiegemeinschaft/ueberschussladen?error=" + quote(str(exc)))
    settings = load_settings()
    return render_template(
        "ueberschussladen.html",
        settings=settings,
        chargers=public_chargers(),
        max_amp=kw_to_amp(float(settings["max_charge_kw"]), int(settings["psm"])),
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/api/ueberschussladen/status")
def api_ueberschussladen_status():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Nicht angemeldet"}), 401
    from ueberschussladen import public_status

    return jsonify(public_status())


@app.route("/api/ueberschussladen/stop", methods=["POST"])
def api_ueberschussladen_stop():
    denied = _require_login()
    if denied:
        return denied
    from ueberschussladen import stop_manual

    try:
        stop_manual()
        return redirect("/energiegemeinschaft/ueberschussladen?message=" + quote("Manuelles Laden beendet."))
    except Exception as exc:
        return redirect("/energiegemeinschaft/ueberschussladen?error=" + quote(str(exc)))


@app.route('/api/energiegemeinschaft')
def api_energiegemeinschaft():
    from boersenhandel import load_settings as load_market, price_view
    from energiegemeinschaft import comparison, load_settings

    settings = load_settings()
    community = (request.args.get("community") or settings["community"]).strip()
    market = load_market()
    try:
        prices = price_view(market["exchange"], "day", market)
        points = prices.get("points") or []
    except Exception:
        points = []
    payload = comparison(points, community)
    return jsonify({"ok": True, **payload})


@app.route('/api/energiegemeinschaft/settings', methods=['POST'])
def api_energiegemeinschaft_settings():
    from energiegemeinschaft import save_settings

    try:
        enabled = None
        if "enabled" in request.form:
            enabled = request.form.get("enabled") in ("1", "true", "on")
        saved = save_settings((request.form.get("community") or "").strip(), enabled)
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    return jsonify({"ok": True, "message": "Energiegemeinschaft gespeichert.", **saved})


def _eg_login():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "Nicht angemeldet"}), 401
    return None


@app.route('/api/energiegemeinschaft/mesh')
def api_energiegemeinschaft_mesh():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import public_status

    return jsonify(public_status())


@app.route('/api/energiegemeinschaft/name', methods=['POST'])
def api_energiegemeinschaft_name():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import local_name, set_display_name

    try:
        name = set_display_name(request.form.get("name") or "")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "display_name": name, "self_name": local_name()})


@app.route('/api/energiegemeinschaft/code', methods=['POST'])
def api_energiegemeinschaft_code():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import generate_and_store_code, set_display_name

    typed = (request.form.get("name") or "").strip()
    if typed:
        try:
            set_display_name(typed)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "invite_code": generate_and_store_code()})


@app.route('/api/energiegemeinschaft/join', methods=['POST'])
def api_energiegemeinschaft_join():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import set_display_name, set_invite_code

    typed = (request.form.get("name") or "").strip()
    if typed:
        try:
            set_display_name(typed)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    try:
        code = set_invite_code((request.form.get("code") or "").strip())
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "invite_code": code})


@app.route('/api/energiegemeinschaft/tailscale', methods=['POST'])
def api_energiegemeinschaft_tailscale():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import connect_tailscale

    ok, message = connect_tailscale((request.form.get("auth_key") or "").strip())
    return jsonify({"ok": ok, "message": message}), (200 if ok else 400)


@app.route('/api/energiegemeinschaft/command', methods=['POST'])
def api_energiegemeinschaft_command():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import send_command

    try:
        entry = send_command(
            (request.form.get("to") or "").strip(),
            (request.form.get("text") or "").strip(),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "command": entry, "inverter_write": False})


@app.route('/api/energiegemeinschaft/member', methods=['POST'])
def api_energiegemeinschaft_member():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import update_member_field

    try:
        update_member_field(
            (request.form.get("name") or "").strip(),
            (request.form.get("field") or "").strip(),
            request.form.get("value") or "",
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.route('/api/energiegemeinschaft/member/settings', methods=['POST'])
def api_energiegemeinschaft_member_settings():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import save_member_admin

    try:
        saved = save_member_admin((request.form.get("name") or "").strip(), request.form)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "admin": saved, "inverter_write": False})


@app.route('/api/energiegemeinschaft/member/delete', methods=['POST'])
def api_energiegemeinschaft_member_delete():
    denied = _eg_login()
    if denied:
        return denied
    from energiegemeinschaft_mesh import remove_member

    try:
        remove_member((request.form.get("name") or "").strip())
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True})


@app.route('/energie/datenquelle')
def energie_datenquelle_page():
    from bms_seite import bms_type_choices, load_settings

    settings = load_settings()
    return render_template(
        "datenquelle.html",
        settings=settings,
        inverters=bms_type_choices(str(settings.get("inverter") or "")),
    )


@app.route('/api/energie/datenquelle')
def api_energie_datenquelle():
    from bms_handoff import source_status
    from bms_seite import load_settings

    settings = load_settings()
    return jsonify({
        "ok": True,
        **source_status(),
        "logger": {
            "ip": settings.get("modbus_host") or settings.get("logger_ip") or "",
            "mac": settings.get("logger_mac") or "",
            "serial": int(settings.get("logger_serial") or 0),
            "tracked_at": settings.get("logger_tracked_at") or "",
        },
    })


@app.route('/api/energie/datenquelle/serial', methods=['POST'])
def api_energie_datenquelle_serial():
    from bms_seite import save_logger_serial

    payload = request.get_json(silent=True) or {}
    raw = request.form.get("logger_serial") or payload.get("logger_serial") or ""
    result = save_logger_serial(raw)
    code = 200 if result.get("ok") else 400
    return jsonify(result), code


@app.route('/wechselrichter-bms')
def wechselrichter_bms_page():
    from bms_seite import bms_type_choices, load_settings

    settings = load_settings()
    return render_template(
        "wechselrichter_bms.html",
        settings=settings,
        inverters=bms_type_choices(str(settings.get("inverter") or "")),
    )


@app.route('/wechselrichter-bms/netzbezug')
def wechselrichter_bms_netzbezug():
    from bms_seite import inverter_choices, load_settings

    settings = load_settings()
    return render_template(
        "bms_netzbezug.html",
        settings=settings,
        inverters=inverter_choices(str(settings.get("inverter") or "")),
    )


@app.route('/api/bms-netzbezug')
def api_bms_netzbezug():
    from bms_seite import status

    return jsonify({"ok": True, **status(record=True)})


@app.route('/api/bms-netzbezug/settings', methods=['POST'])
def api_bms_netzbezug_settings():
    from bms_seite import save_settings

    form = request.form
    updates = {}
    if "inverter" in form:
        updates["inverter"] = form.get("inverter")
    if "real_mode" in form:
        enabled = form.get("real_mode") in ("1", "true", "on")
        updates["real_mode"] = enabled
        updates["manual_off"] = not enabled
        if not enabled:
            updates["planning_hold"] = False
            updates["community_hold"] = False
            updates["exchange_hold"] = False
    if "target_grid_kw" in form:
        updates["target_grid_kw"] = form.get("target_grid_kw") or 0
    if "linear_zukauf" in form:
        updates["linear_zukauf"] = form.get("linear_zukauf") in ("1", "true", "on")
    for key in (
        "idle_grid_w",
        "idle_work_mode",
        "idle_energy_pattern",
        "idle_peak_w",
        "idle_tou_soc",
        "idle_tou_charging",
        "idle_tou_power_w",
        "install_max_charge_a",
        "install_max_discharge_a",
        "install_max_sell_w",
        "install_max_import_w",
        "install_shutdown_soc",
        "install_restart_soc",
        "install_low_soc",
        "install_solar_sell",
        "install_time_of_use",
        "install_grid_charge",
        "install_grid_charge_a",
        "install_microinverter",
        "install_peak_shaving",
        "install_export_cutoff",
    ):
        if key in form:
            updates[key] = form.get(key)
    for key, prefix in (
        ("program_soc", "program_soc_"),
        ("program_power", "program_power_"),
        ("program_charging", "program_charging_"),
    ):
        slots = [form.get(f"{prefix}{index}") for index in range(1, 7)]
        if any(item not in (None, "") for item in slots) and all(item not in (None, "") for item in slots):
            updates[key] = slots
    if "modbus_host" in form:
        updates["modbus_host"] = form.get("modbus_host") or ""
    if "modbus_port" in form:
        updates["modbus_port"] = form.get("modbus_port") or 502
    if "modbus_unit" in form:
        updates["modbus_unit"] = form.get("modbus_unit") or 1
    saved = save_settings(updates)
    wanted_host = str(form.get("modbus_host") or "").strip()
    if "modbus_host" in form and wanted_host and str(saved.get("modbus_host") or "") != wanted_host:
        return jsonify(
            {
                "ok": False,
                "message": "IP nicht bestätigt. MAC und IP wurden nicht übernommen.",
                **saved,
            }
        ), 400
    return jsonify({"ok": True, "message": "Gespeichert.", **saved})


@app.route('/api/bms-netzbezug/install-read', methods=['POST'])
def api_bms_install_read():
    from bms_seite import capture_install_from_inverter

    result = capture_install_from_inverter()
    code = 200 if result.get("ok") else 409
    return jsonify(result), code


@app.route('/api/bms-netzbezug/sonderbetrieb', methods=['GET', 'POST'])
def api_bms_sonderbetrieb():
    from sonderbetrieb import load_view, read_fields, save_fields

    if request.method == 'GET':
        return jsonify(load_view())
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or request.form.get("action") or "save")
    incoming = payload.get("values", payload.get("fields"))
    if action == "read":
        result = read_fields()
    elif incoming is None:
        result = {"ok": False, "message": "Felder fehlen."}
    else:
        result = save_fields(incoming, name=payload.get("name"))
    code = 200 if result.get("ok") else 400
    return jsonify(result), code


@app.route('/api/bms-netzbezug/sonderbetrieb/write', methods=['POST'])
def api_bms_sonderbetrieb_write():
    from sonderbetrieb import write_fields

    payload = request.get_json(silent=True) or {}
    result = write_fields(payload.get("values", payload.get("fields")))
    code = 200 if result.get("ok") else 409
    return jsonify(result), code


@app.route('/api/bms-netzbezug/notstrom', methods=['GET', 'POST'])
def api_bms_notstrom():
    from notstrom import deactivate, load_view, read_from_inverter, save_values, set_wanted

    if request.method == 'GET':
        return jsonify(load_view())
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or request.form.get("action") or "save")
    if action == "read":
        result = read_from_inverter()
    elif action == "off":
        result = deactivate()
    elif action == "want":
        result = set_wanted(payload.get("wanted"))
    else:
        result = save_values(payload.get("values"))
    code = 200 if result.get("ok") else 400
    return jsonify(result), code


@app.route('/api/bms-netzbezug/notstrom/write', methods=['POST'])
def api_bms_notstrom_write():
    from notstrom import write_to_inverter

    payload = request.get_json(silent=True) or {}
    result = write_to_inverter(payload.get("values"), confirmed=payload.get("confirmed"))
    code = 200 if result.get("ok") else 409
    return jsonify(result), code


@app.route('/api/bms-netzbezug/mac-scan', methods=['POST'])
def api_bms_netzbezug_mac_scan():
    from bms_seite import track_logger

    payload = request.get_json(silent=True) or {}
    host = (
        request.form.get("modbus_host")
        or request.form.get("host")
        or payload.get("modbus_host")
        or payload.get("host")
        or ""
    )
    result = track_logger(str(host or "").strip() or None, persist=True)
    code = 200 if result.get("ok") else 404
    return jsonify(result), code


@app.route('/api/bms-netzbezug/inverters/scan', methods=['POST'])
def api_bms_inverters_scan():
    from bms_seite import scan_network_for_inverter

    payload = request.get_json(silent=True) or {}
    inverter = request.form.get("inverter") or payload.get("inverter") or ""
    result = scan_network_for_inverter(str(inverter))
    code = 200 if result.get("ok") or result.get("found") is not None else 404
    return jsonify(result), code


@app.route('/api/bms-netzbezug/inverters/add', methods=['POST'])
def api_bms_inverters_add():
    from bms_seite import add_tracked_inverter

    payload = request.get_json(silent=True) or {}
    mac = request.form.get("mac") or payload.get("mac") or ""
    name = request.form.get("name") or payload.get("name") or ""
    host = request.form.get("ip") or request.form.get("host") or payload.get("ip") or payload.get("host") or ""
    serial_raw = request.form.get("serial") or payload.get("serial") or 0
    try:
        serial = int(serial_raw or 0)
    except (TypeError, ValueError):
        serial = 0
    result = add_tracked_inverter(str(mac), str(name), serial, host=str(host))
    code = 200 if result.get("ok") or result.get("need_serial") else 400
    return jsonify(result), code


@app.route('/api/bms-netzbezug/inverters/delete', methods=['POST'])
def api_bms_inverters_delete():
    from bms_seite import delete_tracked_inverter

    payload = request.get_json(silent=True) or {}
    mac = request.form.get("mac") or payload.get("mac") or ""
    confirm = str(request.form.get("confirm") or payload.get("confirm") or "").lower() in ("1", "true", "yes", "ja")
    result = delete_tracked_inverter(str(mac), confirm_control=confirm)
    code = 200 if result.get("ok") or result.get("needs_confirm") else 400
    return jsonify(result), code

@app.route('/smartmeter', methods=['GET', 'POST'])
def smartmeter():
    settings = load_settings()  # <-- DAS FEHLT aktuell bei GET
    if request.method == 'POST':
        url = request.form['smartmeter_url']
        os.makedirs(ZIELORDNER, exist_ok=True)
        with open(os.path.join(ZIELORDNER, "smartmeter_url.txt"), "w") as f:
            f.write(url)
        settings["smartmeter_url"] = url
        save_settings(settings)
        return redirect('/')
    return render_template('smartmeter.html', settings=settings)  # <-- Variable Ã¼bergeben!

@app.route('/add_miner', methods=['GET', 'POST'])
def add_miner():
    if request.method == 'POST':
        new_miner = {
            "ip": (request.form.get('ip') or '').strip(),
            "username": (request.form.get('username') or 'root').strip(),
            "password": request.form.get('password') or '',
            "model": (request.form.get('model') or '').strip(),
            "note": "",
            "auto": False,
        }
        if not new_miner["ip"]:
            return redirect('/add_miner?error=' + quote('IP-Adresse fehlt'))
        try:
            from ip_recovery import register_miner

            registered = register_miner(new_miner)
        except Exception as exc:
            return redirect('/add_miner?error=' + quote(str(exc)))
        ip = registered.get("ip", new_miner["ip"])
        mac = registered.get("mac")
        if mac:
            msg = f"Miner {ip} hinzugefügt — MAC {mac} automatisch ermittelt."
        else:
            msg = (
                f"Miner {ip} hinzugefügt — MAC wird im Hintergrund ermittelt "
                "(Gerät muss im Netz erreichbar sein)."
            )
        return redirect('/?message=' + quote(msg))
    error = request.args.get('error')
    return render_template('add_miner.html', error=error)

@app.route('/add_device', methods=['GET', 'POST'])
def add_device():
    from device_registry import default_ha_device, load_ha_devices_raw, save_ha_devices
    from gpio_pins import (
        PIN_MAP,
        available_pins_for_select,
        load_gpio_pins_raw,
    )
    from ha_entity_mapping import is_controllable_entity, list_ha_entities
    from urllib.parse import quote

    ha_devices = load_ha_devices_raw()
    gpio_pins = load_gpio_pins_raw()
    if request.method == 'POST':
        entity_id = (request.form.get('entity_id') or '').strip()
        if not entity_id:
            return redirect('/add_device')
        if not is_controllable_entity(entity_id):
            return redirect('/add_device?error=' + quote(
                'Dieses Objekt ist kein schaltbares Gerät (nur Steckdosen, Schalter, Lichter, …).'
            ))
        if any(d.get('entity_id') == entity_id for d in ha_devices):
            return redirect('/add_device')
        entities = {e['entity_id']: e for e in list_ha_entities()}
        ent = entities.get(entity_id, {})
        label = (request.form.get('label') or '').strip()
        if not label:
            label = f"{ent.get('device', '')} · {ent.get('name', entity_id)}".strip(' ·')
        new_dev = default_ha_device(
            entity_id,
            label=label,
            note=(request.form.get('note') or '').strip(),
        )
        ha_devices.append(new_dev)
        save_ha_devices(ha_devices)
        return redirect('/')
    existing_ids = [d.get('entity_id') for d in ha_devices if d.get('entity_id')]
    return render_template(
        'add_device.html',
        ha_devices=ha_devices,
        existing_ids=existing_ids,
        error=request.args.get('error'),
        gpio_pins=gpio_pins,
        available_gpio_pins=available_pins_for_select(gpio_pins),
        pin_bcm_map=PIN_MAP,
        gpio_error=request.args.get('gpio_error'),
    )


@app.route('/add_gpio_pin', methods=['POST'])
def add_gpio_pin():
    from control_algorithm.config import load_config, normalize_device_priority, save_config
    from gpio_pins import (
        AVAILABLE_PINS,
        default_gpio_pin,
        load_gpio_pins_raw,
        pin_id,
        save_gpio_pins,
    )
    from urllib.parse import quote

    try:
        pin = int(request.form.get('pin') or '')
    except ValueError:
        return redirect('/add_device?gpio_error=' + quote('Ungültiger Pin.') + '#gibbo-pins')
    if pin not in AVAILABLE_PINS:
        return redirect('/add_device?gpio_error=' + quote('Dieser Pin ist nicht verfügbar.') + '#gibbo-pins')
    pins = load_gpio_pins_raw()
    if any(int(p.get('pin') or -1) == pin for p in pins):
        return redirect('/add_device?gpio_error=' + quote('Pin bereits zugewiesen.') + '#gibbo-pins')
    try:
        power_kw = float(str(request.form.get('power_kw') or '0').replace(',', '.'))
    except ValueError:
        power_kw = 0.0
    priority = normalize_device_priority(request.form.get('priority', '5'))
    new_pin = default_gpio_pin(
        pin,
        label=(request.form.get('label') or '').strip(),
        note=(request.form.get('note') or '').strip(),
        power_kw=power_kw,
        priority=priority,
    )
    pins.append(new_pin)
    save_gpio_pins(pins)
    # In Steuerungs-Config eintragen (Last/Prio wie bei HA/Miner)
    try:
        cfg = load_config()
        devices = list(cfg.get('devices') or [])
        gid = pin_id(pin)
        devices = [d for d in devices if str(d.get('ip') or '') != gid]
        devices.append({
            'ip': gid,
            'type': 'gpio',
            'pin': pin,
            'enabled': False,
            'power_kw': power_kw,
            'priority': priority,
        })
        cfg['devices'] = devices
        save_config(cfg)
    except Exception:
        pass
    return redirect('/')


@app.route('/delete_gpio_pin', methods=['POST'])
def delete_gpio_pin():
    from control_algorithm.config import load_config, save_config
    from gpio_pins import load_gpio_pins_raw, parse_pin_id, pin_id, save_gpio_pins

    raw = request.form.get('pin_id', '')
    pin = parse_pin_id(raw)
    if pin is None:
        return redirect('/')
    gid = pin_id(pin)
    pins = [p for p in load_gpio_pins_raw() if parse_pin_id(p.get('pin') if p.get('pin') is not None else p.get('id')) != pin]
    save_gpio_pins(pins)
    try:
        cfg = load_config()
        cfg['devices'] = [d for d in (cfg.get('devices') or []) if str(d.get('ip') or '') != gid]
        save_config(cfg)
    except Exception:
        pass
    return redirect('/')


@app.route('/update_gpio_pin_note', methods=['POST'])
def update_gpio_pin_note():
    from gpio_pins import load_gpio_pins_raw, parse_pin_id, save_gpio_pins

    raw = request.form.get('pin_id', '')
    note = request.form.get('note', '')
    pin = parse_pin_id(raw)
    label = raw
    pins = load_gpio_pins_raw()
    for p in pins:
        if parse_pin_id(p.get('pin') if p.get('pin') is not None else p.get('id')) == pin:
            p['note'] = note
            label = p.get('label') or raw
            break
    save_gpio_pins(pins)
    return _action_response(f"Beschreibung für {label} gespeichert.")


@app.route('/gpio_pin_action', methods=['POST'])
def gpio_pin_action():
    from device_registry import execute_device_action
    from gpio_pins import load_gpio_pins_raw, parse_pin_id, pin_id, get_gpio_status_map

    raw = request.form.get('pin_id', '')
    action = request.form.get('action', '')
    action_map = {'on': 'resume', 'off': 'pause', 'resume': 'resume', 'pause': 'pause'}
    action_labels = {'on': 'Ein', 'off': 'Aus', 'resume': 'Resume', 'pause': 'Pause'}
    gpio_action = action_map.get(action)
    if not gpio_action:
        return _action_response("Ungültige Aktion", ok=False)
    pin = parse_pin_id(raw)
    if pin is None:
        return _action_response("Pin nicht gefunden", ok=False)
    gid = pin_id(pin)
    dev = next(
        (
            d for d in load_gpio_pins_raw()
            if parse_pin_id(d.get('pin') if d.get('pin') is not None else d.get('id')) == pin
        ),
        None,
    )
    if not dev:
        return _action_response("Pin nicht gefunden", ok=False)
    ok = execute_device_action(
        {"type": "gpio", "id": gid, "ip": gid, "pin": pin, "label": dev.get("label") or gid},
        gpio_action,
        source="manual",
        actor=_dashboard_actor(),
    )
    label = dev.get('label') or gid
    verb = action_labels.get(action, action)
    msg = f"{label}: {verb} gesendet." if ok else f"{label}: Steuerung fehlgeschlagen."
    status = None
    if ok:
        import time

        # heizstap übernimmt commands.json alle ~0.4s
        for _ in range(8):
            time.sleep(0.2)
            status = get_gpio_status_map().get(gid)
            want = "running" if gpio_action == "resume" else "paused"
            if status == want:
                break
        if not status:
            status = "running" if gpio_action == "resume" else "paused"
    return _action_response(
        msg,
        ok=ok,
        extra={
            "device_status": {
                "pin_id": gid,
                "entity_id": gid,
                "status": status,
            }
        }
        if status
        else None,
    )

@app.route('/delete_device', methods=['POST'])
def delete_device():
    from device_registry import load_ha_devices_raw, save_ha_devices

    entity_id = request.form.get('entity_id', '')
    ha_devices = [d for d in load_ha_devices_raw() if d.get('entity_id') != entity_id]
    save_ha_devices(ha_devices)
    return redirect('/')

@app.route('/update_device_note', methods=['POST'])
def update_device_note():
    from device_registry import load_ha_devices_raw, save_ha_devices

    entity_id = request.form.get('entity_id', '')
    note = request.form.get('note', '')
    ha_devices = load_ha_devices_raw()
    label = entity_id
    for dev in ha_devices:
        if dev.get('entity_id') == entity_id:
            dev['note'] = note
            label = dev.get('label') or entity_id
            break
    save_ha_devices(ha_devices)
    return _action_response(f"Notiz für {label} gespeichert.")

@app.route('/device_action', methods=['POST'])
def device_action():
    from device_registry import execute_device_action, load_ha_devices_raw

    entity_id = request.form.get('entity_id', '')
    action = request.form.get('action', '')
    action_map = {'on': 'resume', 'off': 'pause', 'resume': 'resume', 'pause': 'pause'}
    action_labels = {'on': 'Ein', 'off': 'Aus', 'resume': 'Resume', 'pause': 'Pause'}
    ha_action = action_map.get(action)
    if not ha_action:
        return _action_response("Ungültige Aktion", ok=False)
    dev = next((d for d in load_ha_devices_raw() if d.get('entity_id') == entity_id), None)
    if not dev:
        return _action_response("Gerät nicht gefunden", ok=False)
    device = {
        "type": "ha",
        "entity_id": entity_id,
        "id": entity_id,
        "label": dev.get("label") or entity_id,
    }
    ok = execute_device_action(
        device,
        ha_action,
        source="manual",
        actor=_dashboard_actor(),
    )
    label = dev.get('label') or entity_id
    verb = action_labels.get(action, action)
    if ok:
        msg = f"{label}: {verb} gesendet."
    else:
        msg = f"{label}: Steuerung fehlgeschlagen."
    status = None
    if ok:
        try:
            from device_registry import get_ha_device_status_map
            status = get_ha_device_status_map().get(entity_id)
        except Exception:
            pass
    return _action_response(
        msg,
        ok=ok,
        extra={"device_status": {"entity_id": entity_id, "status": status}} if status else None,
    )

@app.route('/save_settings', methods=['POST'])
def save_avg_minutes():
    settings = load_settings()
    settings["avg_minutes"] = int(request.form.get("avg_minutes", 45))
    save_settings(settings)

    os.makedirs(ZIELORDNER, exist_ok=True)
    with open(os.path.join(ZIELORDNER, "avg_minutes.txt"), "w") as f:
        f.write(str(settings["avg_minutes"]))

    return redirect('/smartmeter')  # â— nicht redirect(url_for('index'))!



@app.route('/delete_miner', methods=['POST'])
def delete_miner():
    ip = request.form['ip']
    try:
        from ip_recovery import remove_miner_completely

        remove_miner_completely(ip)
    except Exception:
        with open(MINER_FILE) as f:
            miners = json.load(f)
        miners = [m for m in miners if m['ip'] != ip]
        with open(MINER_FILE, 'w') as f:
            json.dump(miners, f, indent=2)
    return redirect('/')


@app.route('/api/miner/recovery/pending', methods=['GET'])
def api_recovery_pending():
    try:
        from ip_recovery import list_pending_recovery

        return jsonify(list_pending_recovery())
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route('/api/miner/<path:ip>/recovery/confirm', methods=['POST'])
def api_recovery_confirm(ip):
    body = request.get_json(silent=True) or {}
    exists = bool(body.get("exists"))
    try:
        from ip_recovery import confirm_miner_exists

        ok, message = confirm_miner_exists(ip, exists=exists)
        return jsonify({"ok": ok, "message": message})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

@app.route('/update_note', methods=['POST'])
def update_note():
    ip = request.form['ip']
    note = request.form['note']
    with open(MINER_FILE) as f:
        miners = json.load(f)
    label = ip
    for miner in miners:
        if miner['ip'] == ip:
            label = miner.get('note') or miner.get('model') or ip
            miner['note'] = note
            break
    with open(MINER_FILE, 'w') as f:
        json.dump(miners, f, indent=2)
    return _action_response(f"Notiz für {label} gespeichert.")


def _telegram_config_path():
    return os.path.join(os.path.dirname(__file__), 'telegram_config.json')


def _load_telegram_config():
    path = _telegram_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _mask_telegram_token(token: str) -> str:
    token = str(token or "").strip()
    if len(token) <= 12:
        return ("*" * max(len(token) - 4, 0)) + token[-4:]
    return token[:6] + "…" + token[-4:]


def _notification_tokens_from_config(config: dict) -> list:
    """Nur Benachrichtigungs-Tokens aus telegram_config.json (nie Fehlerbericht)."""
    tokens = []
    raw_list = config.get("telegram_tokens")
    if isinstance(raw_list, list):
        for item in raw_list:
            value = str(item or "").strip()
            if value and value not in tokens:
                tokens.append(value)
    primary = str(config.get("telegram_token") or "").strip()
    if primary and primary not in tokens:
        tokens.insert(0, primary)
    return tokens


def _sync_notification_tokens(config: dict, tokens: list) -> None:
    cleaned = []
    for item in tokens:
        value = str(item or "").strip()
        if value and value not in cleaned:
            cleaned.append(value)
    config["telegram_tokens"] = cleaned
    config["telegram_token"] = cleaned[0] if cleaned else ""


def _save_telegram_config(config: dict) -> None:
    with open(_telegram_config_path(), "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4)


@app.route('/telegrambot', methods=['GET', 'POST'])
def telegrambot():
    message = None
    config = _load_telegram_config()
    tokens = _notification_tokens_from_config(config)

    if request.method == 'POST':
        action = (request.form.get('action') or 'save').strip()
        if action == 'delete_token':
            try:
                index = int(request.form.get('token_index', -1))
            except (TypeError, ValueError):
                index = -1
            if 0 <= index < len(tokens):
                removed = tokens.pop(index)
                _sync_notification_tokens(config, tokens)
                _save_telegram_config(config)
                message = f"Bot-Token {_mask_telegram_token(removed)} entfernt (nur Benachrichtigungen)."
            else:
                message = "Token konnte nicht entfernt werden."
        else:
            new_token = (request.form.get('telegram_token') or "").strip()
            if new_token:
                if new_token not in tokens:
                    tokens.append(new_token)
                    message = "Bot-Token hinzugefügt. Die Liste wurde aktualisiert."
                else:
                    message = "Dieser Bot-Token ist bereits in der Liste."
            else:
                message = "Telegram-Einstellungen erfolgreich gespeichert."
            _sync_notification_tokens(config, tokens)
            config['feed_in_alarm_kw'] = request.form.get(
                'feed_in_alarm_kw', config.get('feed_in_alarm_kw', -100)
            )
            config['high_usage_alarm_kw'] = request.form.get(
                'high_usage_alarm_kw', config.get('high_usage_alarm_kw', 100)
            )
            config['power_outage_enabled'] = '1' in request.form.getlist(
                'power_outage_enabled'
            )
            config['ha_data_monitor_enabled'] = '1' in request.form.getlist(
                'ha_data_monitor_enabled'
            )
            for old_key in (
                'ev_charging_alarm_enabled',
                'ev_charging_alarm_minutes',
                'ev_charging_alarm_kw',
                'speicher_ausfall_enabled',
            ):
                config.pop(old_key, None)
            config.pop('notalarm_enabled', None)
            _save_telegram_config(config)

        config = _load_telegram_config()
        tokens = _notification_tokens_from_config(config)

    from telegram_ha_alarm import ha_monitor_enabled, read_ha_data_state

    ha_state = read_ha_data_state()
    ha_monitor_on = ha_monitor_enabled(config)
    connected_tokens = [
        {"index": idx, "masked": _mask_telegram_token(token)}
        for idx, token in enumerate(tokens)
    ]

    return render_template(
        'telegrambot.html',
        connected_tokens=connected_tokens,
        message=message,
        feed_in_alarm_kw=config.get('feed_in_alarm_kw', -100),
        high_usage_alarm_kw=config.get('high_usage_alarm_kw', 100),
        power_outage_enabled=bool(config.get('power_outage_enabled', False)),
        ha_data_monitor_enabled=ha_monitor_on,
        ha_connection_stable=ha_state.get('stable', False),
        ha_connection_detail=ha_state.get('detail', ''),
    )

@app.route('/automatikmodus', methods=['GET'])
def automatikmodus():
    from automation_rules import load_automation_payload

    payload = load_automation_payload(os.path.dirname(__file__))
    return render_template(
        'automatik.html',
        automation_payload=payload,
        battery_soc=load_battery_soc(),
    )

@app.route('/api/automation/config', methods=['GET', 'POST'])
def api_automation_config():
    from automation_rules import load_automation_payload, save_automation_payload

    backend_dir = os.path.dirname(__file__)
    if request.method == 'GET':
        return jsonify(load_automation_payload(backend_dir))
    try:
        body = request.get_json(silent=True) or {}
        saved = save_automation_payload(body)
        # Kein Dienst-Neustart / keine neuen Terminals: Energiemonitor lädt
        # miners.json / ha_devices.json in jedem Loop neu.
        return jsonify({
            "ok": True,
            **saved,
            "restart_scheduled": False,
            "restart_message": "Gespeichert. Regeln gelten sofort (ohne Neustart).",
        })
    except Exception as exc:
        app.logger.exception("automation save failed")
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.route('/save_automatik', methods=['POST'])
def save_automatik():
    return redirect('/automatikmodus')

@app.route('/zeitsteuerung', methods=['GET'])
def zeitsteuerung():
    from control_algorithm.config import load_config, sort_ha_devices_by_priority, sort_miners_by_priority
    from device_registry import load_gpio_pins_raw, load_ha_devices_raw

    algo_config = load_config()
    with open(MINER_FILE) as f:
        miners = sort_miners_by_priority(json.load(f), algo_config)
    ha_devices = sort_ha_devices_by_priority(load_ha_devices_raw(), algo_config)
    gpio_pins = sorted(
        load_gpio_pins_raw(),
        key=lambda p: (int(p.get("pin") or 0), str(p.get("id") or "")),
    )
    return render_template(
        'zeitsteuerung.html',
        miners=miners,
        ha_devices=ha_devices,
        gpio_pins=gpio_pins,
    )

@app.route('/save_zeitsteuerung', methods=['POST'])
def save_zeitsteuerung():
    from device_registry import (
        load_gpio_pins_raw,
        load_ha_devices_raw,
        save_gpio_pins,
        save_ha_devices,
    )
    from gpio_pins import pin_id as gpio_pin_id
    from scheduler import normalize_hhmm

    with open(MINER_FILE) as f:
        miners = json.load(f)
    for miner in miners:
        ip = miner['ip']
        miner['time_pause'] = f"time_pause_{ip}" in request.form
        miner['time_ths'] = f"time_ths_{ip}" in request.form
        for key in ['pause_time', 'resume_time', 'low_time', 'high_time']:
            miner[key] = normalize_hhmm(request.form.get(f"{key}_{ip}", ''))
    with open(MINER_FILE, 'w') as f:
        json.dump(miners, f, indent=2)

    ha_devices = load_ha_devices_raw()
    for dev in ha_devices:
        eid = dev['entity_id']
        dev['time_pause'] = f"time_pause_{eid}" in request.form
        for key in ['pause_time', 'resume_time']:
            dev[key] = normalize_hhmm(request.form.get(f"{key}_{eid}", ''))
    save_ha_devices(ha_devices)

    gpio_pins = load_gpio_pins_raw()
    for pin in gpio_pins:
        pin_no = pin.get('pin')
        if pin_no is None:
            continue
        gid = str(pin.get('id') or gpio_pin_id(int(pin_no)))
        pin['id'] = gid
        pin['time_pause'] = f"time_pause_{gid}" in request.form
        for key in ['pause_time', 'resume_time']:
            pin[key] = normalize_hhmm(request.form.get(f"{key}_{gid}", ''))
    save_gpio_pins(gpio_pins)
    return redirect('/zeitsteuerung')

@app.route('/miner_action', methods=['POST'])
def miner_action():
    if not session.get('logged_in'):
        return _action_response("Nicht angemeldet.", ok=False)

    from device_registry import execute_device_action, load_miners_raw

    ip = request.form.get('ip', '').strip()
    action = request.form.get('action', '').strip()
    action_labels = {
        'pause': 'Pause',
        'resume': 'Resume',
        'lowpower': 'Low Power',
        'highpower': 'High Power',
    }
    if action not in action_labels:
        return _action_response("Ungültige Aktion", ok=False)

    action_map = {
        'pause': 'pause',
        'resume': 'resume',
        'lowpower': 'low',
        'highpower': 'high',
    }
    mapped = action_map[action]
    ok = False
    msg = "Unbekannter Fehler."
    miner = None

    try:
        miner = next((m for m in load_miners_raw() if m.get('ip') == ip), None)
        if not miner:
            return _action_response("Miner nicht gefunden.", ok=False)

        device = {
            'type': 'miner',
            'ip': ip,
            'label': miner.get('note') or miner.get('model') or ip,
            'username': miner.get('username', 'root'),
            'password': miner.get('password', ''),
        }
        ok = execute_device_action(
            device,
            mapped,
            source="manual",
            actor=_dashboard_actor(),
        )
        label = miner.get('note') or miner.get('model') or ip
        verb = action_labels[action]
        if ok:
            msg = f"{label}: {verb} gesendet."
        else:
            msg = f"{label}: Steuerung fehlgeschlagen (Login/API prüfen)."
    except Exception as exc:
        app.logger.exception('miner_action fehlgeschlagen für %s', ip)
        msg = f"Steuerung fehlgeschlagen: {exc}"
        ok = False

    status = None
    if ok and miner and mapped in ('pause', 'resume'):
        try:
            from miner_control import read_miner_status
            from dashboard_miner_status import update_miner_status_entry

            status = read_miner_status(
                ip,
                miner.get('username', 'root'),
                miner.get('password', ''),
            )
            if not status:
                status = 'paused' if mapped == 'pause' else 'running'
            update_miner_status_entry(ip, status)
        except Exception:
            status = 'paused' if mapped == 'pause' else 'running'
            try:
                from dashboard_miner_status import update_miner_status_entry
                update_miner_status_entry(ip, status)
            except Exception:
                pass

    return _action_response(
        msg,
        ok=ok,
        extra={"device_status": {"ip": ip, "status": status}} if status else None,
    )

@app.route('/steuerungsalgorithmus', methods=['GET'])
def steuerungsalgorithmus():
    from control_algorithm_web import get_page_context

    ctx = get_page_context()
    devices = ctx.get('devices') or []
    from control_service_restart_schedule import load_schedule

    return render_template(
        'steuerungsalgorithmus.html',
        config=ctx['config'],
        devices=devices,
        service_restart_schedule=load_schedule(),
        # Abwärtskompatibel: ältere Templates erwarten miner/ha-Listen
        miner_devices=ctx.get('miner_devices', devices),
        ha_algo_devices=ctx.get('ha_algo_devices', []),
        miners=ctx['miners'],
        ha_devices=ctx.get('ha_devices', []),
        soc_targets=ctx['soc_targets'],
        plant_identity=ctx.get('plant_identity') or {},
        control_switch_on=ctx.get('control_switch_on'),
        message=request.args.get('message'),
        error=request.args.get('error'),
    )


@app.route('/update_steuerungsalgorithmus', methods=['POST'])
def update_steuerungsalgorithmus():
    """Holt neuesten Steuerungsalgorithmus von GitHub, behält lokale Einstellungen."""
    from urllib.parse import quote

    from control_algorithm.updater import update_from_github

    result = update_from_github()
    if result.get('ok'):
        msg = result.get('message') or 'Steuerungsalgorithmus aktualisiert.'
        return redirect('/steuerungsalgorithmus?message=' + quote(msg))
    err = result.get('error') or 'Update fehlgeschlagen.'
    return redirect('/steuerungsalgorithmus?error=' + quote(err))


@app.route('/restart_steuerungsdienste', methods=['POST'])
def restart_steuerungsdienste():
    """Startet die Python-Dienste neu und merkt den periodischen Neustart.

    Das Intervall bleibt „alle drei, oder jedes Monat“ und wird nicht festgelegt.
    """
    from urllib.parse import quote

    from control_service_restart_schedule import INTERVAL_UNRESOLVED, record_periodic_restart
    from public_update import restart_control_services_soon

    record_periodic_restart()
    restart_control_services_soon()
    msg = (
        "Python-Dienste werden neu gestartet (kein Anlagen-Neustart). "
        f"Periodischer Neustart gemerkt: {INTERVAL_UNRESOLVED}. "
        "Intervall nicht festgelegt, deshalb kein Timer."
    )
    return redirect('/steuerungsalgorithmus?message=' + quote(msg))


@app.route('/verbrauchsdaten-zuordnen', methods=['GET'])
def verbrauchsdaten_zuordnen():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from urllib.parse import quote
    return redirect('/?hinweis=' + quote(
        'Sensoren bitte direkt im Stromfluss-Diagramm zuordnen (auf Kästchen klicken).'
    ))


@app.route('/api/flow/control_values')
def api_flow_control_values():
    from dashboard_control import get_control_values
    return jsonify(get_control_values(os.path.dirname(__file__)))


@app.route('/save_steuerungsalgorithmus', methods=['POST'])
def save_steuerungsalgorithmus():
    from control_algorithm_web import save_from_form
    from control_algorithm.config import (
        config_fingerprint,
        invalidate_decision_board_cache,
        load_config,
        load_state,
        save_state,
    )
    from control_algorithm.calibration import maybe_reset_on_config_change

    prev_cfg = load_config()
    cfg, err = save_from_form(request.form)
    if err:
        from urllib.parse import quote
        return redirect('/steuerungsalgorithmus?error=' + quote(err))
    mode_changed = (
        bool(prev_cfg.get('enabled')) != bool(cfg.get('enabled'))
        or bool(prev_cfg.get('dry_run', True)) != bool(cfg.get('dry_run', True))
    )
    switched_to_off = bool(cfg.get('enabled')) and bool(cfg.get('dry_run')) and (
        not bool(prev_cfg.get('dry_run', True)) or not bool(prev_cfg.get('enabled'))
    )
    state = load_state()
    state, anchor_activated = maybe_reset_on_config_change(state, cfg)
    state['config_fingerprint'] = config_fingerprint(cfg)
    # Sofort im State sichtbar – nicht erst nach dem nächsten 10-Min-Tick
    state['dry_run'] = bool(cfg.get('dry_run', True))
    invalidate_decision_board_cache(state)
    if anchor_activated:
        state.pop('forecast_cache', None)
    # Kein synchrones run_tick() hier – blockiert Flask 20+ s (Wetter + 7-Tage-Bilanz).
    # Daemon übernimmt; bei Moduswechsel (bes. Testmodus) sofort neu starten.
    daemon_msg = ''
    if cfg.get('enabled'):
        state['force_weather_refresh'] = True
        try:
            from control_algorithm.daemon_control import ensure_control_daemon

            # Testmodus / Aktiv / Aus→An: Hard-Restart → sofortiger Tick mit neuem dry_run
            need_restart = mode_changed or switched_to_off
            if ensure_control_daemon(restart=need_restart):
                if switched_to_off:
                    daemon_msg = ' Steuerung aus – lernt weiter, schaltet nicht.'
                elif need_restart:
                    daemon_msg = ' Steuerungs-Daemon neu gestartet.'
                else:
                    daemon_msg = ' Steuerungs-Daemon läuft.'
            else:
                daemon_msg = (
                    ' Hinweis: Steuerungs-Daemon konnte nicht gestartet werden '
                    '(Terminal „Steuerungsalgorithmus“ manuell starten).'
                )
        except Exception:
            daemon_msg = ' Hinweis: Daemon-Start fehlgeschlagen – prüfe Logs.'
    else:
        try:
            from control_algorithm.daemon_control import stop_daemon

            stop_daemon()
            daemon_msg = ' Steuerungs-Daemon gestoppt.'
        except Exception:
            pass
    save_state(state)
    from urllib.parse import quote
    msg = 'Einstellungen gespeichert.' + daemon_msg
    if anchor_activated:
        kwh = state.get('reference_anchor_kwh')
        msg += (
            f' Referenz-Anker für 24 h aktiv: bei 100 % Schönwetter '
            f'Prognose-Basis = {kwh:.0f} kWh (kWp × Sonnenstunden). '
            f'Slot-Faktoren werden in dieser Zeit nicht angepasst. '
            f'Prognose wird beim nächsten Daemon-Tick aktualisiert.'
        )
    elif cfg.get('enabled'):
        if switched_to_off or mode_changed:
            msg += ' Neuer Modus gilt sofort (Daemon-Neustart).'
        else:
            msg += ' Prognose wird beim nächsten Daemon-Tick aktualisiert (ca. 6 s).'
    return redirect('/steuerungsalgorithmus?message=' + quote(msg))


@app.route('/api/control_algorithm/runtime_locks', methods=['POST'])
def api_control_algorithm_runtime_locks():
    """Schaltet Mindestlaufzeit und An-/Aus-Bindung des Algorithmus.

    Die Sperre nach einem menschlichen Schaltbefehl bleibt unverändert.
    """
    from control_algorithm.config import load_config, save_config

    data = request.get_json(silent=True) or {}
    raw = data.get("enabled", request.form.get("enabled"))
    enabled = str(raw).strip().lower() not in ("0", "false", "off", "aus", "nein")
    cfg = load_config()
    cfg["algo_runtime_locks_enabled"] = enabled
    save_config(cfg)
    return jsonify({"ok": True, "algo_runtime_locks_enabled": enabled})


@app.route('/api/control_algorithm/control_switch', methods=['POST'])
def api_control_algorithm_control_switch():
    """Schaltet nur die Ausgänge. Lernen, Standort, Speicher und PV bleiben."""
    from control_algorithm.config import load_state, save_state
    from control_algorithm_web import apply_control_switch, control_switch_is_on

    data = request.get_json(silent=True) or {}
    raw = data.get("active", request.form.get("active"))
    active = str(raw).strip().lower() not in ("0", "false", "off", "aus", "nein", "")
    prev = None
    try:
        from control_algorithm.config import load_config

        prev = load_config()
    except Exception:
        prev = {}
    cfg = apply_control_switch(active)
    state = load_state()
    state["dry_run"] = bool(cfg.get("dry_run", True))
    save_state(state)
    message = (
        "Steuerung ein."
        if control_switch_is_on(cfg)
        else "Steuerung aus. Lernen läuft weiter, es wird nichts geschaltet."
    )
    try:
        from control_algorithm.daemon_control import ensure_control_daemon

        changed = (
            bool((prev or {}).get("dry_run", True)) != bool(cfg.get("dry_run", True))
            or not bool((prev or {}).get("enabled"))
        )
        ensure_control_daemon(restart=changed)
    except Exception:
        message += " Daemon-Start fehlgeschlagen."
    return jsonify({
        "ok": True,
        "active": control_switch_is_on(cfg),
        "enabled": True,
        "dry_run": bool(cfg.get("dry_run", True)),
        "message": message,
    })


@app.route('/api/control_algorithm/accept_suggestion', methods=['POST'])
def api_control_algorithm_accept_suggestion():
    """Kopiert ein Vorschlagsfeld in die Config und sperrt es."""
    from control_algorithm_web import accept_plant_field

    data = request.get_json(silent=True) or {}
    field = data.get("field") or request.form.get("field") or ""
    cfg, err = accept_plant_field(str(field))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({
        "ok": True,
        "field": field,
        "value": cfg.get(field),
        "values": {field: cfg.get(field)},
        "pv_layout": cfg.get("pv_layout"),
        "pv_kwp": cfg.get("pv_kwp"),
        "pv_azimuth_east": cfg.get("pv_azimuth_east"),
        "pv_azimuth_west": cfg.get("pv_azimuth_west"),
        "city_display": cfg.get("city_display"),
    })


@app.route('/api/control_algorithm/night_lock', methods=['POST'])
def api_control_algorithm_night_lock():
    """Schaltet nur die erzwungenen Nachtsperren-Pausen.

    PV-Safety, Budget, SoC-Ziel und die übrigen Regeln bleiben unverändert.
    """
    from control_algorithm.config import load_config, save_config

    data = request.get_json(silent=True) or {}
    raw = data.get("enabled", request.form.get("enabled"))
    enabled = str(raw).strip().lower() not in ("0", "false", "off", "aus", "nein")
    cfg = load_config()
    cfg["night_lock_enabled"] = enabled
    save_config(cfg)
    return jsonify({"ok": True, "night_lock_enabled": enabled})


@app.route('/api/control_algorithm/status')
def api_control_algorithm_status():
    from control_algorithm_web import api_status
    return jsonify(api_status())


@app.route('/api/control_algorithm/logic_gate_layout', methods=['POST', 'DELETE'])
def api_logic_gate_layout():
    from datetime import datetime

    from control_algorithm.config import load_state, save_state
    from control_algorithm.logic_gate import LOGIC_GATE_LAYOUT_REV

    state = load_state()
    if request.method == 'DELETE':
        state.pop('logic_gate_layout', None)
        save_state(state)
        return jsonify({'ok': True, 'reset': True})

    data = request.get_json(silent=True) or {}
    positions = data.get('positions')
    edge_waypoints = data.get('edge_waypoints')
    layout_rev = str(data.get('layout_rev') or LOGIC_GATE_LAYOUT_REV)
    if not isinstance(positions, dict):
        return jsonify({'ok': False, 'error': 'positions required'}), 400

    clean = {}
    for nid, pos in positions.items():
        if not isinstance(pos, dict):
            continue
        try:
            clean[str(nid)] = {'x': float(pos['x']), 'y': float(pos['y'])}
        except (KeyError, TypeError, ValueError):
            continue
    if not clean:
        return jsonify({'ok': False, 'error': 'no valid positions'}), 400

    clean_edges = {}
    if isinstance(edge_waypoints, dict):
        for ek, pos in edge_waypoints.items():
            if not isinstance(pos, dict):
                continue
            try:
                clean_edges[str(ek)] = {'x': float(pos['x']), 'y': float(pos['y'])}
            except (KeyError, TypeError, ValueError):
                continue

    state['logic_gate_layout'] = {
        'layout_rev': layout_rev,
        'positions': clean,
        'edge_waypoints': clean_edges,
        'updated_at': datetime.now().isoformat(timespec='seconds'),
    }
    save_state(state)
    return jsonify({
        'ok': True,
        'count': len(clean),
        'edge_count': len(clean_edges),
        'layout_rev': layout_rev,
    })


@app.route('/api/ha/entities')
def api_ha_entities():
    from ha_entity_mapping import list_ha_entities, load_config, mapped_entity_ids, snapshot_updated_at

    # Standard: nur verfügbare Sensoren — alte, nicht mehr erreichbare Entity-IDs
    # nicht mehr in Zuordnungs-Dropdowns. ?all=1 für Debug.
    want_all = str(request.args.get('all') or '').strip().lower() in ('1', 'true', 'yes')
    keep = mapped_entity_ids(load_config()) if not want_all else None
    entities = list_ha_entities(available_only=not want_all, keep_entity_ids=keep)
    updated = snapshot_updated_at()
    message = ""
    if not entities:
        message = (
            "Keine Home-Assistant-Sensoren. Die Datenbrücke hat noch keine Liste "
            "nach /dev/shm/ha_snapshot.json geschrieben."
            if not updated
            else "Home Assistant meldet gerade keine zuordenbaren Sensoren."
        )
    return jsonify({
        "entities": entities,
        "updated_at": updated,
        "count": len(entities),
        "available_only": not want_all,
        "message": message,
    })


@app.route('/api/ha/controllable_entities')
def api_ha_controllable_entities():
    from ha_entity_mapping import list_controllable_entities, snapshot_updated_at

    entities = list_controllable_entities()
    return jsonify({
        "entities": entities,
        "updated_at": snapshot_updated_at(),
        "count": len(entities),
    })


@app.route('/api/ha/device_status')
def api_ha_device_status():
    from device_registry import get_ha_device_status_map

    return jsonify(get_ha_device_status_map())


@app.route('/api/gpio/pin_status')
def api_gpio_pin_status():
    from device_registry import get_gpio_status_map

    return jsonify(get_gpio_status_map())


@app.route('/api/ha/mapping', methods=['GET', 'POST'])
def api_ha_mapping():
    from ha_entity_mapping import (
        get_visibility,
        live_values_for_mapping,
        load_config,
        parse_json_to_config,
        save_config,
    )

    if request.method == 'POST':
        if not session.get('logged_in'):
            return jsonify({"ok": False, "error": "Nicht angemeldet"}), 401
        payload = request.get_json(silent=True) or {}
        try:
            cfg = parse_json_to_config(payload)
            path = save_config(cfg)
            from dashboard_config import load_config as load_dash_config
            from dashboard_config import save_config as save_dash_config
            from dashboard_config import sync_wohnhaus_direct_series

            dash = sync_wohnhaus_direct_series(load_dash_config(), cfg)
            save_dash_config(dash)
            sync_ha_dashboard(cfg)
            try:
                from energy_timeseries_24h import record_sample

                record_sample(os.path.dirname(__file__), force=True)
            except Exception:
                pass
            return jsonify({"ok": True, "path": str(path), "config": cfg})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    cfg = load_config()
    return jsonify({
        "config": cfg,
        "live": live_values_for_mapping(cfg),
        "visibility": get_visibility(cfg),
    })


@app.route('/api/ha/visibility')
def api_ha_visibility():
    from ha_entity_mapping import get_visibility, load_config

    return jsonify(get_visibility(load_config()))


@app.route('/grundverbrauchsrechner', methods=['GET'])
def grundverbrauchsrechner():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    return render_template('grundverbrauchsrechner.html')


@app.route('/api/grundverbrauch', methods=['GET'])
def api_grundverbrauch():
    """Bericht für die Seite. new_risk_kw geht ins BMS, recommended_kw bleibt die Anzeige."""
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "nicht angemeldet"}), 401
    from grundverbrauch_rechner import get_report

    report = get_report(os.path.dirname(__file__))
    report["new_risk_display_only"] = False
    return jsonify(report)


@app.route('/api/mehrbedarf-morgen', methods=['GET', 'POST'])
def api_mehrbedarf_morgen():
    """Gespeicherter Mehrbedarf morgen in kW. Nur Merker, kein Registerschreiben."""
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "nicht angemeldet"}), 401
    from telegram_energy import (
        format_mehrbedarf_saved_message,
        load_mehrbedarf_record,
        mehrbedarf_expires_iso,
        parse_mehrbedarf_kw,
        save_mehrbedarf_kw,
    )

    base = os.path.dirname(__file__)
    if request.method == 'GET':
        record = load_mehrbedarf_record(base)
        return jsonify({
            "ok": True,
            "kw": record.get("kw"),
            "expires_at": mehrbedarf_expires_iso(record.get("expires_at")),
        })
    payload = request.get_json(silent=True) or {}
    raw = request.form.get("kw")
    if raw in (None, "") and isinstance(payload, dict):
        raw = payload.get("kw")
    expires_raw = request.form.get("expires_at")
    if expires_raw in (None, "") and isinstance(payload, dict):
        expires_raw = payload.get("expires_at")
    value = parse_mehrbedarf_kw(raw)
    if value is None:
        return jsonify({"ok": False, "message": "Bitte eine gültige kW-Zahl eingeben, zum Beispiel 10."}), 400
    try:
        saved = save_mehrbedarf_kw(base, value, expires_at=expires_raw)
    except ValueError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    record = load_mehrbedarf_record(base)
    expires = record.get("expires_at")
    return jsonify({
        "ok": True,
        "kw": saved,
        "expires_at": mehrbedarf_expires_iso(expires),
        "message": format_mehrbedarf_saved_message(saved, expires),
    })


@app.route('/api/grundverbrauch/annahmen', methods=['POST'])
def api_grundverbrauch_annahmen():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "nicht angemeldet"}), 401
    from grundverbrauch_rechner import save_assumptions

    payload = request.get_json(silent=True) or {}
    modes = payload.get("modes") if isinstance(payload, dict) else None
    if not isinstance(modes, dict):
        return jsonify({"ok": False, "error": "modes fehlt"}), 400
    try:
        report = save_assumptions(os.path.dirname(__file__), modes)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    report["ok"] = True
    return jsonify(report)


@app.route('/api/grundverbrauch/ziele', methods=['POST'])
def api_grundverbrauch_ziele():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "nicht angemeldet"}), 401
    from grundverbrauch_rechner import save_targets

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Ungültige Anfrage"}), 400
    updates = {}
    if "soc_hold_enabled" in payload:
        updates["soc_hold_enabled"] = payload.get("soc_hold_enabled") in (True, 1, "1", "true", "on")
    if "weather_adjust_enabled" in payload:
        updates["weather_adjust_enabled"] = payload.get("weather_adjust_enabled") in (True, 1, "1", "true", "on")
    if "soc_hold_percent" in payload:
        updates["soc_hold_percent"] = payload.get("soc_hold_percent")
    if "soc_hold_horizon_hours" in payload:
        updates["soc_hold_horizon_hours"] = payload.get("soc_hold_horizon_hours")
    if "safety_enabled" in payload:
        updates["safety_enabled"] = payload.get("safety_enabled") in (True, 1, "1", "true", "on")
    if "safety_interval_minutes" in payload:
        updates["safety_interval_minutes"] = payload.get("safety_interval_minutes")
    if "safety_interval_value" in payload:
        updates["safety_interval_value"] = payload.get("safety_interval_value")
    if "safety_interval_unit" in payload:
        updates["safety_interval_unit"] = payload.get("safety_interval_unit")
    if "safety_divisor" in payload:
        updates["safety_divisor"] = payload.get("safety_divisor")
    for key in (
        "rest_soc_setpoint_percent",
        "rest_bv_risk_tomorrow_percent",
        "rest_bv_risk_day_after_percent",
        "rest_total_risk_percent",
        "rest_weather_buffer_max_kw",
        "purchase_min_soc_percent",
    ):
        if key in payload:
            updates[key] = payload.get(key)
    try:
        report = save_targets(os.path.dirname(__file__), updates)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    report["ok"] = True
    return jsonify(report)


@app.route('/statistik-konfigurieren', methods=['GET'])
def statistik_konfigurieren():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from dashboard_config import FLOW_ICONS, load_config, source_options_with_custom
    from dashboard_control import CONTROL_BINDINGS, CONTROL_ROLE_LABELS, get_control_values

    return render_template(
        'statistik_konfigurieren.html',
        dash_config=load_config(),
        source_options=source_options_with_custom(),
        flow_icons=FLOW_ICONS,
        control_bindings=CONTROL_BINDINGS,
        control_role_labels=CONTROL_ROLE_LABELS,
        control_live=get_control_values(os.path.dirname(__file__)),
        message=request.args.get('message'),
        error=request.args.get('error'),
    )


@app.route('/steuerungsreset', methods=['POST'])
def steuerungsreset():
    """Nur nach selbst getipptem Passwort und eigener Bestätigung."""
    from control_algorithm.config import BACKEND_DIR, load_state, save_state
    from control_algorithm.steuerungsreset import (
        RESET_MODES,
        apply_manual_reset,
        authorize_reset,
    )

    password = request.form.get("password") or ""
    confirm = request.form.get("confirm") or ""
    error = authorize_reset(password, confirm)
    if error:
        status = 403 if error == "Falsches Passwort." else 400
        return jsonify({"ok": False, "error": error}), status
    mode = (request.form.get("mode") or "").strip()
    if mode not in RESET_MODES:
        return jsonify({"ok": False, "error": "Bitte einen Punkt wählen."}), 400
    state = load_state()
    try:
        result = apply_manual_reset(str(BACKEND_DIR), mode, state)
    except Exception as exc:
        return jsonify({"ok": False, "error": "Reset fehlgeschlagen: " + str(exc)}), 500
    save_state(state)
    return jsonify({"ok": True, "message": result["message"], "mode": mode})


def _load_other_fleet():
    from fleet_berichte import other_controllers
    from fernsteuerung import enrich

    return enrich(other_controllers())


def _main_controller() -> bool:
    try:
        from public_update import is_publisher

        return bool(is_publisher())
    except Exception:
        return False


def _fern_auth():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "message": "Anmeldung fehlt."}), 401
    if not _main_controller():
        return jsonify({"ok": False, "message": "Nur auf der Hauptsteuerung."}), 403
    return None


def _fern_fleet():
    denied = _fern_auth()
    if denied:
        return None, denied
    try:
        return _load_other_fleet(), None
    except Exception as exc:
        return None, (jsonify({"ok": False, "message": str(exc) or "Berichtsstand nicht lesbar."}), 502)


def _fleet_row(rows, device_id):
    wanted = str(device_id or "").strip()
    for row in rows:
        if str(row.get("id") or "") == wanted:
            return row
    return None


@app.route('/fehlerberichte', methods=['GET'])
def fehlerberichte():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from error_reports_ui import build_status

    fleet = None
    fleet_error = ""
    publisher = False
    try:
        from public_update import is_publisher

        publisher = bool(is_publisher())
    except Exception:
        publisher = False
    if publisher:
        try:
            fleet = _load_other_fleet()
        except Exception:
            fleet = []
            fleet_error = "Meldungen der anderen Steuerungen sind gerade nicht lesbar."
    return render_template(
        'fehlerberichte.html',
        status=build_status(),
        fleet=fleet,
        fleet_error=fleet_error,
    )


@app.route('/api/fehlerberichte/status', methods=['GET'])
def api_fehlerberichte_status():
    if not session.get('logged_in'):
        return jsonify({"error": "unauthorized"}), 401
    from error_reports_ui import build_status

    return jsonify(build_status())


@app.route('/api/fehlerberichte/wuensche', methods=['POST'])
def api_fehlerberichte_wuensche():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    from error_reports_ui import save_wishes, send_wishes_now

    payload = request.get_json(silent=True) or {}
    text = payload.get("text")
    if text is None:
        text = request.form.get("text") or ""
    saved = save_wishes(str(text))
    if saved:
        sent = send_wishes_now()
        ok = bool(sent.get("ok"))
        message = (
            "Gespeichert und per Telegram gesendet."
            if ok
            else (sent.get("message") or "Gespeichert. Telegram-Versand ist fehlgeschlagen.")
        )
    else:
        ok = True
        message = "Änderungswünsche aus der Outbox genommen."
    _publish_fleet_later()
    return jsonify({"ok": ok, "message": message, "text": saved})


def _publish_fleet_later() -> None:
    """Stand für die Hauptsteuerung, ohne die Seite auf GitHub warten zu lassen."""
    import threading

    def run() -> None:
        try:
            from fleet_berichte import publish_local

            publish_local()
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()


@app.route('/api/fehlerberichte/andere', methods=['GET'])
def api_fehlerberichte_andere():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Anmeldung fehlt.", "controllers": []}), 401
    publisher = False
    try:
        from public_update import is_publisher

        publisher = bool(is_publisher())
    except Exception:
        publisher = False
    if not publisher:
        return jsonify({"ok": True, "publisher": False, "controllers": []})
    try:
        controllers = _load_other_fleet()
    except Exception as exc:
        return jsonify(
            {"ok": False, "publisher": True, "message": str(exc) or "Berichtsstand nicht lesbar.", "controllers": []}
        ), 502
    return jsonify({"ok": True, "publisher": True, "controllers": controllers})


def _fern_body():
    return request.get_json(silent=True) or {}


def _fern_fail(exc):
    return jsonify({"ok": False, "message": str(exc) or "Fernsteuerung fehlgeschlagen."}), 400


def _device_view(row):
    return {
        "id": row.get("id") or "",
        "name": row.get("name") or "",
        "ip": row.get("ip") or "",
        "ip_source": row.get("ip_source") or "",
        "online": row.get("online"),
        "ssh_user": row.get("ssh_user") or "piminer",
        "vnc_port": row.get("vnc_port") or 5900,
        "has_ssh_password": bool(row.get("has_ssh_password")),
    }


@app.route('/api/fehlerberichte/fern/pubkey', methods=['GET'])
def api_fern_pubkey():
    """Öffentlicher Flottenschlüssel dieses Pis — Gegenstellen können ihn in authorized_keys legen."""
    from fernsteuerung import FernError, fleet_public_key

    try:
        key = fleet_public_key()
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True, "public_key": key, "comment": "cm-fleet@piminer"})


@app.route('/api/fehlerberichte/fern/adresse', methods=['POST'])
def api_fern_adresse():
    rows, error = _fern_fleet()
    if error:
        return error
    body = _fern_body()
    row = _fleet_row(rows, body.get("id"))
    if row is None:
        return jsonify({"ok": False, "message": "Unbekannte Steuerung."}), 404
    from fernsteuerung import FernError, current_peers, load_store, resolve_row, save_override

    try:
        save_override(
            row["id"],
            body.get("ip") or "",
            body.get("ssh_user") or "",
            body.get("vnc_port"),
            ssh_password=body.get("ssh_password") if "ssh_password" in body else None,
            clear_password=bool(body.get("clear_ssh_password")),
        )
    except FernError as exc:
        return _fern_fail(exc)
    fresh = resolve_row(row, current_peers(), load_store())
    return jsonify({"ok": True, "message": "Adresse gespeichert.", "device": _device_view(fresh)})


@app.route('/api/fehlerberichte/fern/sessions', methods=['GET'])
def api_fern_sessions():
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import list_sessions

    return jsonify({"ok": True, "sessions": list_sessions()})


@app.route('/api/fehlerberichte/fern/session', methods=['DELETE'])
def api_fern_session_close():
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import FernError, close_session

    try:
        close_session(str(_fern_body().get("alias") or ""))
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True, "message": "Verbindung geschlossen."})


@app.route('/api/fehlerberichte/fern/ssh', methods=['POST'])
def api_fern_ssh():
    rows, error = _fern_fleet()
    if error:
        return error
    body = _fern_body()
    row = _fleet_row(rows, body.get("id"))
    if row is None:
        return jsonify({"ok": False, "message": "Unbekannte Steuerung."}), 404
    from fernsteuerung import FernError, launch_local_terminal, open_ssh

    connect_row = dict(row)
    if body.get("ssh_password"):
        connect_row["ssh_password"] = str(body.get("ssh_password") or "")
    try:
        opened = open_ssh(connect_row, str(body.get("via_alias") or ""), rows)
        if body.get("local"):
            launch_local_terminal(opened)
    except FernError as exc:
        payload = {"ok": False, "message": str(exc) or "Fernsteuerung fehlgeschlagen."}
        if getattr(exc, "need_password", False):
            payload["need_password"] = True
        return jsonify(payload), 401
    if body.get("ssh_password"):
        try:
            from fernsteuerung import save_override

            save_override(
                row["id"],
                row.get("ip") or "",
                row.get("ssh_user") or "",
                row.get("vnc_port") or 5900,
                ssh_password=str(body.get("ssh_password") or ""),
            )
        except FernError:
            pass
    message = "Terminal auf diesem Pi geöffnet." if body.get("local") else "SSH verbunden. Der Flottenschlüssel liegt auf dem Gerät."
    return jsonify({"ok": True, "message": message, "session": opened})


@app.route('/api/fehlerberichte/fern/schluessel', methods=['POST'])
def api_fern_schluessel():
    """Öffentlichen Schlüssel auf der Gegenstelle eintragen, wenn SSH gerade abgelehnt wird."""
    rows, error = _fern_fleet()
    if error:
        return error
    body = _fern_body()
    row = _fleet_row(rows, body.get("id"))
    if row is None:
        return jsonify({"ok": False, "message": "Unbekannte Steuerung."}), 404
    from fernsteuerung import FernError, install_authorized_key, open_ssh, save_override

    password = str(body.get("ssh_password") or "")
    try:
        written = install_authorized_key(
            row,
            str(body.get("public_key") or ""),
            password,
            str(body.get("via_alias") or ""),
            rows,
        )
        opened = open_ssh(row, str(body.get("via_alias") or ""), rows)
    except FernError as exc:
        payload = {"ok": False, "message": str(exc) or "Schlüssel konnte nicht eingetragen werden."}
        if getattr(exc, "need_password", False):
            payload["need_password"] = True
            payload["repair"] = True
        else:
            payload["repair"] = True
        return jsonify(payload), 401 if getattr(exc, "need_password", False) else 400
    if password:
        try:
            save_override(
                row["id"],
                row.get("ip") or "",
                row.get("ssh_user") or "",
                row.get("vnc_port") or 5900,
                ssh_password=password,
            )
        except FernError:
            pass
    return jsonify({
        "ok": True,
        "message": "Schlüssel in authorized_keys eingetragen. SSH verbunden.",
        "session": opened,
        "keys": len(written),
    })


@app.route('/api/fehlerberichte/fern/vnc', methods=['POST'])
def api_fern_vnc():
    rows, error = _fern_fleet()
    if error:
        return error
    row = _fleet_row(rows, _fern_body().get("id"))
    if row is None:
        return jsonify({"ok": False, "message": "Unbekannte Steuerung."}), 404
    from fernsteuerung import FernError, launch_vnc

    try:
        opened = launch_vnc(row)
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True, "message": "RealVNC gestartet.", "session": opened})


@app.route('/api/fehlerberichte/fern/terminal', methods=['POST'])
def api_fern_terminal():
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import FernError, open_terminal

    try:
        term_id = open_terminal(str(_fern_body().get("alias") or ""))
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True, "term_id": term_id})


@app.route('/api/fehlerberichte/fern/terminal/<term_id>/stream', methods=['GET'])
def api_fern_terminal_stream(term_id):
    denied = _fern_auth()
    if denied:
        return denied
    from flask import Response, stream_with_context
    from fernsteuerung import iter_terminal, terminal_for

    if terminal_for(term_id) is None:
        return jsonify({"ok": False, "message": "Terminal ist nicht offen."}), 404
    return Response(
        stream_with_context(iter_terminal(term_id)),
        mimetype="application/octet-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route('/api/fehlerberichte/fern/terminal/<term_id>/input', methods=['POST'])
def api_fern_terminal_input(term_id):
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import FernError, write_terminal

    data = _fern_body().get("data")
    if not isinstance(data, str):
        return jsonify({"ok": False, "message": "Eingabe fehlt."}), 400
    try:
        write_terminal(term_id, data)
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True})


@app.route('/api/fehlerberichte/fern/terminal/<term_id>/size', methods=['POST'])
def api_fern_terminal_size(term_id):
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import FernError, resize_terminal

    body = _fern_body()
    try:
        resize_terminal(term_id, body.get("cols"), body.get("rows"))
    except FernError as exc:
        return _fern_fail(exc)
    return jsonify({"ok": True})


@app.route('/api/fehlerberichte/fern/terminal/<term_id>', methods=['DELETE'])
def api_fern_terminal_close(term_id):
    denied = _fern_auth()
    if denied:
        return denied
    from fernsteuerung import close_terminal

    close_terminal(term_id)
    return jsonify({"ok": True})


@app.route('/api/fehlerberichte/send', methods=['POST'])
def api_fehlerberichte_send():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    from error_reports_ui import run_send_now

    return jsonify(run_send_now())


@app.route('/api/fehlerberichte/test', methods=['POST'])
def api_fehlerberichte_test():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    from error_reports_ui import run_test

    return jsonify(run_test())


@app.route('/api/fehlerberichte/vorschau', methods=['POST'])
def api_fehlerberichte_vorschau():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    from error_reports_ui import run_preview

    return jsonify(run_preview())


@app.route('/api/dashboard/config', methods=['GET', 'POST'])
def api_dashboard_config():
    from dashboard_config import (
        load_config,
        parse_json_payload,
        save_config,
        source_options_with_custom,
    )

    if request.method == 'POST':
        if not session.get('logged_in'):
            return jsonify({"ok": False, "error": "Nicht angemeldet"}), 401
        payload = request.get_json(silent=True) or {}
        try:
            cfg = parse_json_payload(payload)
            path = save_config(cfg)
            sync_ha_dashboard()
            return jsonify({
                "ok": True,
                "path": str(path),
                "config": load_config(),
                "source_options": source_options_with_custom(),
            })
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    cfg = load_config()
    return jsonify({
        "config": cfg,
        "source_options": source_options_with_custom(cfg),
    })


@app.route('/save_ha_mapping', methods=['POST'])
def save_ha_mapping():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from urllib.parse import quote

    from ha_entity_mapping import parse_form_to_config, save_config

    try:
        cfg = parse_form_to_config(request.form)
        path = save_config(cfg)
        sync_ha_dashboard(cfg)
    except Exception as exc:
        return redirect('/?hinweis=' + quote(f'Speichern fehlgeschlagen: {exc}'))
    return redirect('/?hinweis=' + quote(f'Sensoren gespeichert ({path.name}).'))


_REBOOT_HELPER = "/usr/local/sbin/piminer-reboot"


def _schedule_pi_reboot() -> str | None:
    """Prüft den freigegebenen Neustart-Befehl und übergibt ihn danach an systemd.

    None heißt: der Neustart ist angenommen. Sonst steht hier der Text für die Seite.
    Die Antwort geht zuerst an den Browser, der eigentliche Aufruf folgt kurz danach.
    """
    try:
        probe = subprocess.run(
            ["sudo", "-n", _REBOOT_HELPER, "--check"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return "Die Prüfung des Neustarts hat zu lange gedauert. Es wurde nichts neu gestartet."
    except OSError as exc:
        return f"Neustart konnte nicht gestartet werden: {exc}"
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        return detail or "systemd hat den Neustart abgelehnt. Es wurde nichts neu gestartet."

    def _fire() -> None:
        try:
            subprocess.run(
                ["sudo", "-n", _REBOOT_HELPER],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:
            return

    threading.Timer(1.5, _fire).start()
    return None


@app.route('/reboot', methods=['GET', 'POST'])
def reboot():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    try:
        from pi_auto_reboot import mark_rebooted
        from pi_auto_reboot import status as auto_reboot_status

        auto_reboot = auto_reboot_status()
    except Exception:
        mark_rebooted = None
        auto_reboot = {
            "enabled": False,
            "interval_days": 30,
            "interval_label": "einmal pro Monat",
            "next_due_at": None,
        }

    error = None
    scheduled = False
    if request.method == 'POST':
        error = _schedule_pi_reboot()
        scheduled = error is None
        if scheduled and mark_rebooted is not None:
            try:
                mark_rebooted()
            except Exception:
                pass
    return render_template(
        'reboot.html',
        error=error,
        scheduled=scheduled,
        auto_reboot=auto_reboot,
    )


@app.route('/api/reboot/auto', methods=['GET', 'POST'])
def api_reboot_auto():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet."}), 401
    from pi_auto_reboot import save_settings as save_auto_reboot
    from pi_auto_reboot import status as auto_reboot_status

    if request.method == 'GET':
        return jsonify({"ok": True, **auto_reboot_status()})
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    if not payload and request.form:
        payload = {
            "enabled": request.form.get("enabled") in ("1", "true", "on"),
            "interval_days": request.form.get("interval_days"),
        }
    updates = {}
    if "enabled" in payload:
        updates["enabled"] = bool(payload.get("enabled"))
    if "interval_days" in payload and payload.get("interval_days") not in (None, ""):
        updates["interval_days"] = payload.get("interval_days")
    if updates:
        save_auto_reboot(updates)
    return jsonify({"ok": True, "message": "Auto-Neustart gespeichert.", **auto_reboot_status()})



def public_update_status() -> dict:
    try:
        from public_update import dashboard_status

        return dashboard_status()
    except Exception:
        return {
            "upload_allowed": False,
            "uploading": False,
            "downloading": False,
            "local_version": 0,
            "remote_version": None,
            "local_version_display": "0.00",
            "remote_version_display": "nicht prüfbar",
            "next_version": 0,
            "next_version_display": "0.00",
            "pending_updates": 0,
            "phase": "",
            "progress": 0,
            "message": "Update-Status nicht verfügbar.",
            "notes": [],
            "skipped_files": [],
            "syntax_errors": [],
            "confirm_needed": False,
            "role": "download",
            "auto_update": False,
            "auto_update_available": False,
            "crypt_state": "",
            "crypt_ready": True,
            "crypt_message": "",
            "device_id": "",
            "hostname": "",
            "signing_available": False,
            "admin_available": False,
            "repo_url": "",
        }


@app.route('/api/public-update/status')
def api_public_update_status():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    return jsonify({"ok": True, **public_update_status()})


@app.route('/api/public-update/upload', methods=['POST'])
def api_public_update_upload():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from public_update import start_upload

    payload = request.get_json(silent=True) or {}
    ok, message = start_upload(force=bool(payload.get("force")))
    return jsonify({"ok": ok, "message": message, **public_update_status()}), (200 if ok else 409)


@app.route('/api/public-update/auto', methods=['POST'])
def api_public_update_auto():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from public_update import set_auto_update

    payload = request.get_json(silent=True) or {}
    ok, message = set_auto_update(bool(payload.get("enabled")))
    return jsonify({"ok": ok, "message": message, **public_update_status()}), (200 if ok else 409)


@app.route('/api/public-update/admin', methods=['POST'])
def api_public_update_admin():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from public_update import start_admin_publish

    payload = request.get_json(silent=True) or {}
    ok, message = start_admin_publish(
        targets=payload.get("targets") or "all",
        set_config=payload.get("set_config") or {},
        files=payload.get("files") or {},
        run_as_root=str(payload.get("run_as_root") or ""),
        note=str(payload.get("note") or ""),
    )
    return jsonify({"ok": ok, "message": message, **public_update_status()}), (200 if ok else 409)


@app.route('/api/public-update/versions')
def api_public_update_versions():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from public_update import fetch_published_versions, is_publisher

    if is_publisher():
        return jsonify({
            "ok": True,
            "versions": [],
            "keep": 1,
            "message": "Dieser Pi veröffentlicht. Die Rohdatei wird hier nicht als Update geladen.",
        })
    versions = fetch_published_versions(use_cache=False)
    return jsonify({
        "ok": versions is not None,
        "versions": versions or [],
        "keep": 1,
        "message": "" if versions is not None else "Die öffentliche Versionsdatei ist gerade nicht abrufbar.",
    })


@app.route('/api/public-update/download', methods=['POST'])
def api_public_update_download():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from public_update import start_download

    payload = request.get_json(silent=True) or {}
    raw = payload.get("version")
    version = None
    if raw not in (None, "", 0, "0"):
        try:
            version = int(raw)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "Unbekannte Version.", **public_update_status()}), 400
    ok, message = start_download(version)
    return jsonify({"ok": ok, "message": message, **public_update_status()}), (200 if ok else 409)



@app.route('/dienste')
def dienste():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    from service_control import all_status
    return render_template('dienste.html', services=all_status())


@app.route('/api/services/status')
def api_services_status():
    if not session.get('logged_in'):
        return jsonify({"error": "unauthorized"}), 401
    from service_control import all_status
    return jsonify({"services": all_status()})


@app.route('/api/services/start/<service_id>', methods=['POST'])
def api_service_start(service_id):
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from service_control import start_homeassistant, start_miner, start_tailscale
    starters = {
        "miner": start_miner,
        "homeassistant": start_homeassistant,
        "tailscale": start_tailscale,
    }
    starter = starters.get(service_id)
    if not starter:
        return jsonify({"ok": False, "message": "Unbekannter Dienst"}), 404
    ok, message = starter()
    return jsonify({"ok": ok, "message": message})


@app.route('/api/services/start-all', methods=['POST'])
def api_services_start_all():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "message": "Nicht angemeldet"}), 401
    from service_control import start_all
    results = start_all()
    return jsonify({"ok": all(r["ok"] for r in results), "results": results})

EM_DIR = os.path.join(os.path.dirname(__file__), "energy_monitor")


def _read_em_file(filename, default="n/a"):
    """Liest Energy-Monitor-Datei; bei MINER_RAM_CACHE zuerst /dev/shm."""
    base = os.path.dirname(__file__)
    try:
        from miner_flow_data import _read_em_text

        v = _read_em_text(base, filename)
        return v if v is not None else default
    except Exception:
        path = os.path.join(EM_DIR, filename)
        try:
            with open(path, "r", encoding="utf-8") as f:
                value = f.read().strip()
                return value if value else default
        except Exception:
            return default


@app.route('/energy_data')
def energy_data():
    bat = load_battery_data()
    computed = compute_aktueller_verbrauch_kw(
        os.path.dirname(__file__), bat.get("power_kw")
    )
    grid = _read_em_file("energy_value.txt")
    try:
        from miner_flow_data import direct_role_numbers

        numbers = direct_role_numbers()
        if numbers and numbers.get("grid_kw") is not None:
            from miner_flow_data import _format_direct_kw

            grid = _format_direct_kw(numbers["grid_kw"])
    except Exception:
        pass
    return jsonify({
        "current": computed or "n/a",
        "grid": grid,
        "avg": _read_em_file("energy_avg.txt"),
    })


from energy_stats_24h import get_stats_24h, accumulate_from_flow as accumulate_24h
from energy_stats_30d import get_stats_30d, accumulate_from_flow as accumulate_30d
from energy_stats_year import get_stats_year, accumulate_from_flow as accumulate_year
from energy_monthly_peak_15min import get_monthly_peak, update_monthly_peak
from energy_timeseries_24h import get_timeseries_24h, maybe_record_sample
import time


def _kw_text(value):
    if not isinstance(value, (int, float)):
        return ""
    return f"{float(value):.2f}".replace(".", ",") + " kW"


def _euro_text(value):
    if not isinstance(value, (int, float)):
        return ""
    return f"{float(value):.2f}".replace(".", ",") + " €"


def _dashboard_monatsspitze():
    """Echte und hypothetische Monatsspitze plus Tarif und Kosten."""
    base = os.path.dirname(__file__)
    try:
        from billing_month_peak import (
            billing_month_peak,
            hypothetical_month_peak,
            load_peak_entry,
            peak_money,
        )

        measured = billing_month_peak(base)
        uncovered = hypothetical_month_peak(base)
        entry = load_peak_entry(base)
    except Exception:
        measured, uncovered, entry = {}, {}, {}
    measured = measured if isinstance(measured, dict) else {}
    uncovered = uncovered if isinstance(uncovered, dict) else {}
    entry = entry if isinstance(entry, dict) else {}
    calculated = measured.get("peak_kw")
    calculated_hypo = uncovered.get("peak_kw")
    # Nur die Rechnung aus _highest_quarter. Eine gespeicherte Eingabe gilt nicht.
    peak_kw = calculated if isinstance(calculated, (int, float)) else None
    hypo_kw = calculated_hypo if isinstance(calculated_hypo, (int, float)) else None
    tariff = entry.get("tariff_eur_per_kw")
    if not isinstance(tariff, (int, float)):
        tariff = None
    try:
        from billing_month_peak import peak_money

        money = peak_money(peak_kw, hypo_kw, tariff)
    except Exception:
        money = {}
    return {
        "peak_kw": peak_kw,
        "peak_kw_calculated": peak_kw,
        "peak_overridden": False,
        "text": _kw_text(peak_kw),
        "label": str(measured.get("label") or ""),
        "hypothetical_kw": hypo_kw,
        "hypothetical_kw_calculated": hypo_kw,
        "hypothetical_overridden": False,
        "hypothetical_text": _kw_text(hypo_kw),
        "hypothetical_label": str(uncovered.get("label") or ""),
        "tariff_eur_per_kw": tariff,
        "cost_eur": money.get("cost_eur"),
        "cost_text": _euro_text(money.get("cost_eur")),
        "hypothetical_cost_eur": money.get("hypothetical_cost_eur"),
        "hypothetical_cost_text": _euro_text(money.get("hypothetical_cost_eur")),
        "saved_eur": money.get("saved_eur"),
        "saved_text": _euro_text(money.get("saved_eur")),
    }


@app.route('/flow_data')
def flow_data():
    # Kacheln und die vier Rollensummen lesen dieselbe direkte Sensorliste.
    from miner_flow_data import flow_roles_status

    lib = flow_roles_status()
    if not lib.get("ok"):
        return jsonify({
            "ok": False,
            "library_ok": False,
            "error": lib.get("error") or "Rollenbibliothek flow_roles fehlt.",
            "role_sums": {},
        }), 503
    flow = build_flow_response(os.path.dirname(__file__), load_battery_soc, None)
    flow["library_ok"] = True
    try:
        from control_algorithm.config import load_config, load_state
        from control_algorithm.pv_pattern_estimate import role_overview_yields

        algo_state = load_state()
        algo_cfg = load_config()
        flow["role_pv"] = role_overview_yields(algo_state, algo_cfg)
        try:
            from yield_estimates import load_yield_estimates

            estimates = load_yield_estimates(algo_state)
            flow["role_pv"]["weather_today_kwh"] = estimates.get("weather_today_kwh")
            flow["role_pv"]["pattern_kwh"] = estimates.get("pattern_kwh")
            flow["role_pv"]["assumed_today_kwh"] = estimates.get("weather_today_kwh")
        except Exception:
            flow["role_pv"]["weather_today_kwh"] = None
        try:
            from control_algorithm.calibration import learning_factor_display

            flow["role_pv"]["learning_factor"] = learning_factor_display(algo_state)
        except Exception:
            flow["role_pv"]["learning_factor"] = None
        try:
            from grundverbrauch_rechner import (
                _load_state,
                _state_path,
                dashboard_yield_anomaly,
            )

            gvr_state = _load_state(_state_path(os.path.dirname(__file__)))
            overlay = dashboard_yield_anomaly(
                algo_state,
                algo_cfg,
                gvr_state.get("pv_anomaly")
                if isinstance(gvr_state.get("pv_anomaly"), dict)
                else None,
            )
            if overlay.get("anomaly_zero"):
                flow["role_pv"]["anomaly_zero"] = True
                flow["role_pv"]["anomaly_lines"] = overlay.get("anomaly_lines") or []
        except Exception:
            pass
    except Exception:
        flow["role_pv"] = {
            "assumed_today_kwh": None,
            "weather_today_kwh": None,
            "pattern_kwh": None,
            "override_active": False,
        }
    from miner_flow_data import apply_direct_flow_tiles, apply_direct_role_alignment

    apply_direct_flow_tiles(flow)
    apply_direct_role_alignment(flow)
    try:
        from dashboard_config import build_consumer_statistics, load_config as load_dash_config

        flow["consumer_statistics"] = build_consumer_statistics(load_dash_config(), flow)
    except Exception:
        pass
    flow["monatsspitze"] = _dashboard_monatsspitze()
    return jsonify(flow)


@app.route('/api/monatsspitze', methods=['POST'])
def api_monatsspitze():
    if not session.get('logged_in'):
        return jsonify({"ok": False, "error": "nicht angemeldet"}), 401
    from billing_month_peak import save_peak_entry

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Ungültige Anfrage"}), 400
    updates = {}
    if "tariff_eur_per_kw" in payload:
        updates["tariff_eur_per_kw"] = payload.get("tariff_eur_per_kw")
    try:
        save_peak_entry(os.path.dirname(__file__), updates)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    result = _dashboard_monatsspitze()
    result["ok"] = True
    return jsonify(result)


@app.route('/battery_data')
def battery_data():
    return jsonify(load_battery_data())


@app.route('/miner_status')
def miner_status():
    details = load_miner_status_details()
    payload = {ip: info.get("status") for ip, info in details.items()}
    payload["_details"] = details
    return jsonify(payload)


@app.route('/hashrate_timeseries_24h')
def hashrate_timeseries_24h():
    from hashrate_timeseries import get_hashrate_timeseries

    return jsonify(get_hashrate_timeseries(os.path.dirname(__file__)))


@app.route('/energy_stats_24h')
def energy_stats_24h():
    return jsonify(get_stats_24h(os.path.dirname(__file__)))


@app.route('/energy_timeseries_24h')
def energy_timeseries_24h():
    day = (request.args.get("date") or "").strip() or None
    return jsonify(get_timeseries_24h(os.path.dirname(__file__), day=day))


@app.route('/energy_stats_30d')
def energy_stats_30d():
    return jsonify(get_stats_30d(os.path.dirname(__file__)))


@app.route('/energy_stats_year')
def energy_stats_year():
    return jsonify(get_stats_year(os.path.dirname(__file__)))


@app.route('/monthly_peak_15min')
def monthly_peak_15min():
    return jsonify(get_monthly_peak(os.path.dirname(__file__)))


HA_SYNC_INTERVAL_SEC = 30


def sync_ha_dashboard(cfg=None):
    """HA-Snapshot → energy_monitor/*.txt für Dashboard und Statistik."""
    from ha_entity_mapping import load_config
    from energy_monitor.ha_live_reader import write_dashboard_files

    base = os.path.dirname(__file__)
    cfg = cfg or load_config()
    write_dashboard_files(cfg)
    accumulate_24h(base)
    # Stündlich Live-Werte auf SD spiegeln → nach Stromausfall kein Monat-alter Fallback
    try:
        from ram_cache import maybe_flush_timeseries

        maybe_flush_timeseries(base)
    except Exception:
        pass


_grundverbrauch_tick_at = 0.0


def _maybe_tick_grundverbrauch(base: str) -> None:
    global _grundverbrauch_tick_at
    now = time.time()
    try:
        from grundverbrauch_rechner import FORWARD_REFRESH_SEC
    except Exception:
        FORWARD_REFRESH_SEC = 7200
    if now - _grundverbrauch_tick_at < FORWARD_REFRESH_SEC:
        return
    _grundverbrauch_tick_at = now
    try:
        from grundverbrauch_rechner import tick as tick_grundverbrauch

        tick_grundverbrauch(base)
    except Exception:
        pass


_auto_reboot_tick_at = 0.0
AUTO_REBOOT_CHECK_SEC = 60.0


def _maybe_tick_auto_reboot() -> None:
    """Fälligen Auto-Neustart einmal pro Minute prüfen."""
    global _auto_reboot_tick_at
    now = time.time()
    if now - _auto_reboot_tick_at < AUTO_REBOOT_CHECK_SEC:
        return
    _auto_reboot_tick_at = now
    try:
        from pi_auto_reboot import maybe_fire_reboot

        maybe_fire_reboot(_schedule_pi_reboot)
    except Exception:
        pass


def _energy_stats_loop():
    base = os.path.dirname(__file__)
    while True:
        try:
            update_monthly_peak(base)
            maybe_record_sample(base)
            _maybe_tick_grundverbrauch(base)
            _maybe_tick_auto_reboot()
        except Exception:
            pass
        time.sleep(5)


def _ha_dashboard_loop():
    import traceback

    while True:
        try:
            sync_ha_dashboard()
        except Exception as exc:
            # Nicht still schlucken: nach Reboot sonst stundenlang tote Dashboard-Daten
            print(f"[HA-Sync] Fehler: {type(exc).__name__}: {exc}", flush=True)
            traceback.print_exc()
        time.sleep(HA_SYNC_INTERVAL_SEC)


_stats_thread_started = False
_ha_sync_thread_started = False


def start_energy_stats_thread():
    global _stats_thread_started
    if _stats_thread_started:
        return
    _stats_thread_started = True
    threading.Thread(target=_energy_stats_loop, daemon=True).start()


def start_ha_dashboard_thread():
    global _ha_sync_thread_started
    if _ha_sync_thread_started:
        return
    _ha_sync_thread_started = True
    threading.Thread(target=_ha_dashboard_loop, daemon=True).start()


start_energy_stats_thread()
start_ha_dashboard_thread()

try:
    from ueberschussladen import start_runtime_thread

    start_runtime_thread()
except Exception as exc:
    print(f"[Überschussladen] Start fehlgeschlagen: {exc}", flush=True)


def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


TELEGRAM_CONFIG_FILE = "telegram_config.json"


def save_telegram_token(token):
    config = _load_telegram_config()
    tokens = _notification_tokens_from_config(config)
    value = str(token or "").strip()
    if value and value not in tokens:
        tokens.append(value)
    elif value:
        tokens = [value] + [t for t in tokens if t != value]
    _sync_notification_tokens(config, tokens)
    _save_telegram_config(config)


def load_telegram_token():
    tokens = _notification_tokens_from_config(_load_telegram_config())
    return tokens[0] if tokens else ""


def open_browser():
    if os.environ.get("MINER_OPEN_BROWSER") != "1":
        return
    subprocess.Popen(["xdg-open", f"http://{get_ip()}:5000"])


if __name__ == "__main__":
    os.environ["MINER_DASHBOARD_APP"] = "1"
    try:
        from miner_flow_data import flow_roles_status

        lib = flow_roles_status()
        if not lib.get("ok"):
            print(lib.get("error") or "Rollenbibliothek flow_roles fehlt.", flush=True)
    except Exception as exc:
        print(f"Rollenbibliothek flow_roles fehlt: {exc}", flush=True)
    try:
        from yield_estimates import yield_estimates_status

        est = yield_estimates_status()
        if not est.get("ok"):
            print(est.get("error") or "Schätzbibliothek yield_estimates fehlt.", flush=True)
    except Exception as exc:
        print(f"Schätzbibliothek yield_estimates fehlt: {exc}", flush=True)
    start_energy_stats_thread()
    start_ha_dashboard_thread()
    from energiegemeinschaft_mesh import start_mesh
    from bms_seite import _ensure_writer
    start_mesh()
    _ensure_writer()
    try:
        from public_update import start_auto_update
        start_auto_update()
    except Exception as exc:
        print(f"Auto-Update nicht gestartet: {exc}", flush=True)
    if os.environ.get("MINER_OPEN_BROWSER") == "1":
        threading.Timer(1.0, open_browser).start()
    app.run(host="0.0.0.0", port=5000, threaded=True)

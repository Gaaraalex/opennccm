"""Salud del equipo en cada respaldo (app/devhealth.py): tiempo encendido, CPU, disco y temperatura con las salidas de
cada fabricante; los avisos (reinicio, disco, temperatura, fuente o ventilador que pasa a fallar) una vez por cambio; y
un respaldo de verdad contra un Cisco IOS simulado que deja la salud en la ficha y sus alarmas en la campana."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

tmp = tempfile.mkdtemp()
os.environ["NCM_DATA_DIR"] = tmp
os.environ["NCM_KEY_FILE"] = os.path.join(tmp, "secret.key")
os.environ.setdefault("NCM_USO_URL", "http://127.0.0.1:9/x")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from app import devhealth as H  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def sec(cmd, text):
    return H.MARK + cmd + "\n" + text


D, HR, M = 86400, 3600, 60
# --- tiempo encendido en todos sus formatos
for txt, want in [("3d4h5m6s", 3 * D + 4 * HR + 5 * M + 6), ("1w2d03:04:05", 9 * D + 3 * HR + 4 * M + 5),
                  ("2 weeks, 3 days, 4 hours, 5 minutes", 17 * D + 4 * HR + 5 * M),
                  ("1 year, 2 weeks, 1 day, 0 hours, 7 minutes", 365 * D + 15 * D + 7 * M),
                  ("3 days 4 hrs 5 mins 6 secs", 3 * D + 4 * HR + 5 * M + 6),
                  ("3 day(s), 4 hour(s), 5 minute(s), 6 second(s)", 3 * D + 4 * HR + 5 * M + 6),
                  ("3 day(s), 04:05:06", 3 * D + 4 * HR + 5 * M + 6), ("2w5d 04:00", 19 * D + 4 * HR),
                  ("00:42:10", 42 * M + 10)]:
    check(f"duración «{txt}»", H.duration(txt) == want, H.duration(txt))

# --- MikroTik: todo sale del inventario («/system resource print») y de la parte de atrás («/system health print»)
ROS_INV = """                   uptime: 3d4h5m6s
                  version: 7.20 (stable)
               build-time: 2025-10-01 10:00:00
              free-memory: 900.5MiB
             total-memory: 1024.0MiB
                 cpu-load: 7%
           free-hdd-space: 6.4MiB
          total-hdd-space: 128.0MiB
"""
ROS_HEALTH = """### chasis: /system health print without-paging
Columns: NAME, VALUE, TYPE
#  NAME                VALUE  TYPE
0  cpu-temperature     52     C
1  psu1-state          ok
2  fan1-speed          6690   RPM
3  board-temperature1  41     C
"""
h = H.parse(ROS_INV, None, ROS_HEALTH)
check("MikroTik: encendido", h["up"] == 3 * D + 4 * HR + 5 * M + 6, h)
check("MikroTik: CPU", h["cpu"] == 7, h)
check("MikroTik: disco al 95 % (6,4 de 128 MiB libres)", h["disk"]["pct"] == 95 and h["disk"]["total"] == 128 * 1024 ** 2, h)
check("MikroTik: la mayor temperatura (CPU 52 °C)", h["temp"] == 52, h)
h6 = H.parse("uptime: 1w2d03:04:05\ncpu-load: 12%\n", None, "### chasis: /system health print\nvoltage: 24.1V\ntemperature: 45C\n")
check("RouterOS 6: «temperature: 45C»", h6["temp"] == 45 and h6["up"] == 9 * D + 3 * HR + 4 * M + 5, h6)

# --- Cisco IOS
IOS_VER = "Cisco IOS Software, C2960X Software\nR1 uptime is 2 weeks, 3 days, 4 hours, 5 minutes\nSystem restarted at 10:00:00 UTC Mon Oct 13 2026\n"
IOS_RAW = (sec("show processes cpu | include CPU utilization",
               "CPU utilization for five seconds: 5%/0%; one minute: 3%; five minutes: 2%") + "\n"
           + sec("dir | include bytes total", "122185728 bytes total (12218572 bytes free)"))
IOS_ENV = ("### chasis: show environment all\nFAN 1 is OK\nSYSTEM TEMPERATURE is OK\nInlet Temperature Value: 33 Degree Celsius\n"
           "Yellow Threshold : 46 Degree Celsius\nRed Threshold    : 56 Degree Celsius\n")
h = H.parse(IOS_VER, IOS_RAW, IOS_ENV)
check("Cisco: encendido «uptime is…»", h["up"] == 17 * D + 4 * HR + 5 * M, h)
check("Cisco: CPU de cinco minutos", h["cpu"] == 2, h)
check("Cisco: flash al 90 %", h["disk"]["pct"] == 90, h)
check("Cisco: temperatura sin tomar los umbrales", h["temp"] == 33, h)

# --- Juniper
JUN_RAW = "\n".join([
    sec("show system uptime", "Current time: 2026-12-17 10:00:00 UTC\nSystem booted: 2026-11-28 06:00:00 UTC (2w5d 04:00 ago)\n"
        " 10:00AM  up 19 days,  4:00, 1 user, load averages: 0.10, 0.20, 0.30\n"),
    sec("show chassis routing-engine", "Routing Engine status:\n    Temperature                 40 degrees C / 104 degrees F\n"
        "    CPU temperature             45 degrees C / 113 degrees F\n"
        "    Total memory                2048 MB Max  1024 MB used ( 50 percent)\n    CPU utilization:\n"
        "      User                       2 percent\n      Idle                      95 percent\n"
        "    Uptime                         19 days, 4 hours, 0 minutes, 12 seconds\n"),
    sec("show system storage", "Filesystem              Size       Used      Avail  Capacity  Mounted on\n"
        "/dev/gpt/junos          1.3G       1.1G       100M       92%  /.mount\n"
        "tmpfs                   3.4G        64K       3.4G        0%  /.mount/tmp\n"
        "/dev/md0.uzip            40M        40M         0B      100%  /.mount/packages/mnt/os-runtime\n"
        "/dev/gpt/var            2.7G       500M       2.0G       20%  /.mount/var\n")])
h = H.parse("Hostname: R1\nModel: vmx\nJunos: 19.4R1.10\n", JUN_RAW)
check("Junos: encendido por «System booted (… ago)»", h["up"] == 19 * D + 4 * HR, h)
check("Junos: CPU = 100 − Idle", h["cpu"] == 5, h)
check("Junos: disco de /.mount, sin las imágenes de paquetes (100 %)", h["disk"]["pct"] == 92, h)
check("Junos: temperatura en °C aunque la línea siga en °F", h["temp"] == 45, h)

# --- Huawei
h = H.parse("HUAWEI S5720-28X-LI-AC Routing Switch uptime is 12 days, 3 hours, 5 minutes\n",
            sec("display cpu-usage", "CPU Usage Stat. Cycle: 60 (Second)\nCPU Usage            : 6% Max: 25%\n")
            + "\n" + sec("dir", "Directory of flash:/\n  0  -rw-  1,024  Jan 01 2026 vrpcfg.zip\n\n1,048,576 KB total (524,288 KB free)\n"))
check("Huawei: encendido, CPU y flash", h["up"] == 12 * D + 3 * HR + 5 * M and h["cpu"] == 6 and h["disk"]["pct"] == 50, h)
h = H.parse("", sec("dir", "508,416 KB total available (194,608 KB free)"))
check("Huawei: «KB total available»", h["disk"]["pct"] == 62, h)

# --- Extreme EXOS
h = H.parse("System UpTime:      3 days 4 hours 5 minutes 6 seconds.\n",
            sec("show temperature", "Field Replaceable Units               Temp (C)   Status   Min  Normal  Max\n"
                "--------------------------------------------------------------------------\n"
                "Switch          : X440G2-48p-10G4        45.50   Normal   -10  0-66    76\n"))
check("EXOS: encendido y temperatura (sin los límites de la tabla)", h["up"] == 3 * D + 4 * HR + 5 * M + 6 and h["temp"] == 45.5, h)

# --- FastPath (EdgeSwitch)
h = H.parse("System Up Time................................ 0 days 1 hrs 5 mins 0 secs\n",
            sec("show process cpu", "  PID  Name   5Secs  60Secs  300Secs\n...\n Total CPU Utilization     3.22%   2.98%   3.10%\n"))
check("EdgeSwitch: encendido y CPU", h["up"] == HR + 5 * M and h["cpu"] == 3, h)

# --- Linux, pfSense y FortiGate
h = H.parse("", "\n".join([sec("cat /proc/uptime", "12345.67 54321.00"),
                           sec("df -P /", "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 10000000 9500000 500000 95% /"),
                           sec("cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null", "45000\n52000")]))
check("Linux: /proc/uptime, df y thermal_zone", h["up"] == 12345 and h["disk"]["pct"] == 95 and h["disk"]["free"] == 500000 * 1024
      and h["temp"] == 52, h)
h = H.parse("", sec("sysctl -n kern.boottime", "{ sec = %d, usec = 0 } Thu Dec 17 10:00:00 2026" % (int(time.time()) - 7200)))
check("pfSense/OPNsense: kern.boottime", abs(h["up"] - 7200) < 5, h)
h = H.parse("", sec("get system performance status", "CPU states: 1% user 0% system 0% nice 97% idle 0% iowait 0% irq 2% softirq\n"
                    "Memory: 2055952k total, 1062576k used (51.7%)\nUptime: 3 days,  4 hours,  5 minutes\n"))
check("FortiGate: CPU y encendido", h["cpu"] == 3 and h["up"] == 3 * D + 4 * HR + 5 * M, h)
check("sin datos: no hay salud", H.parse("Model: X\n", "% Invalid input detected") is None)

# --- avisos: una vez por cambio
t0 = datetime(2026, 12, 17, 10, 0, 0)
prev = {"at": t0.isoformat(), "up": 1000000, "disk": {"pct": 85}, "temp": 70}
a = H.alerts("SW1", prev, {"up": 600}, t0 + timedelta(hours=1), False, None, None)
check("reinicio: aviso", len(a) == 1 and a[0][0] == "warning" and "se reinició" in a[0][1] and "10 min" in a[0][1], a)
a = H.alerts("SW1", prev, {"up": 600}, t0 + timedelta(hours=1), True, None, None)
check("reinicio por el firmware: solo info", a and a[0][0] == "info" and "firmware" in a[0][1], a)
check("sin reinicio: nada", H.alerts("SW1", prev, {"up": 1000000 + 3600}, t0 + timedelta(hours=1), False, None, None) == [])
check("primera lectura: no hay reinicio que ver", H.alerts("SW1", None, {"up": 60}, t0, False, None, None) == [])
a = H.alerts("SW1", prev, {"disk": {"pct": 92, "free": 10 * 1024 ** 2, "total": 128 * 1024 ** 2}}, t0, False, None, None)
check("disco pasa el límite: aviso con lo libre", a and a[0][0] == "warning" and "92 %" in a[0][1] and "10.0 MiB" in a[0][1], a)
check("disco sigue alto: no se repite", H.alerts("SW1", {"disk": {"pct": 92}}, {"disk": {"pct": 93}}, t0, False, None, None) == [])
a = H.alerts("SW1", prev, {"disk": {"pct": 98}}, t0, False, None, None)
check("disco casi lleno: mayor", a and a[0][0] == "major", a)
a = H.alerts("SW1", prev, {"temp": 82.4}, t0, False, None, None)
check("temperatura pasa el límite", a and "82 °C" in a[0][1], a)
check("límite propio de temperatura", H.alerts("SW1", prev, {"temp": 82}, t0, False, None, None, temp_c=90) == [])
ok_rear = {"psu": [{"n": "PSU1", "s": "ok"}, {"n": "PSU2", "s": "ok"}], "fan": [{"n": "Fan 1", "s": "ok"}]}
bad_rear = {"psu": [{"n": "PSU1", "s": "ok"}, {"n": "PSU2", "s": "fail", "st": "No Input Power"}], "fan": [{"n": "Fan 1", "s": "fail"}]}
a = H.alerts("SW1", None, None, t0, False, ok_rear, bad_rear)
check("fuente y ventilador que pasan a fallar: mayor", [x[0] for x in a] == ["major", "major"]
      and "la fuente PSU2 falla (No Input Power)" in a[0][1] and "ventilador Fan 1" in a[1][1], a)
check("siguen fallando: no se repite", H.alerts("SW1", None, None, t0, False, bad_rear, bad_rear) == [])

# --- un respaldo de verdad contra un Cisco IOS simulado
from app import services  # noqa: E402
from app.crypto import encrypt  # noqa: E402
from app.db import Credential, Device, Event, SessionLocal, init_db, select  # noqa: E402

init_db()
s = socket.socket()
s.bind(("127.0.0.1", 0))
port = s.getsockname()[1]
s.close()
sim = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fakedev.py"), str(port)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
for _ in range(60):
    try:
        socket.create_connection(("127.0.0.1", port), 1).close()
        break
    except OSError:
        time.sleep(0.5)
try:
    with SessionLocal() as db:
        c = Credential(name="lab", username="admin", password_enc=encrypt("cisco"))
        db.add(c)
        db.flush()
        d = Device(name="SW-SALUD", host="127.0.0.1", port=port, device_type="cisco_ios", credential_id=c.id)
        db.add(d)
        db.commit()
        dev_id = d.id

    def events():
        with SessionLocal() as db:
            return [e.message for e in db.scalars(select(Event).where(Event.category == "Salud del equipo").order_by(Event.id))]

    check("primer respaldo", services.backup_device(dev_id) == "first")
    with SessionLocal() as db:
        hl = json.loads(db.get(Device, dev_id).health or "null")
    check("la salud queda guardada (encendido de «show version»)", hl and hl["up"] == 14 * D and hl.get("at"), hl)
    ev = events()
    check("primer respaldo: avisa la fuente y el ventilador que ya fallan",
          any("fuente 1B" in m or "fuente PSU 1B" in m or "1B" in m for m in ev) and any("ventilador" in m for m in ev), ev)
    n = len(ev)
    services.backup_device(dev_id)
    check("segundo respaldo: no repite los avisos", len(events()) == n, events()[n:])
    with SessionLocal() as db:  # la lectura anterior decía 100 días encendido hace un minuto: se reinició
        d = db.get(Device, dev_id)
        old = json.loads(d.health)
        old.update(up=100 * D, at=(datetime.fromisoformat(old["at"]) - timedelta(minutes=1)).isoformat())
        d.health = json.dumps(old)
        db.commit()
    services.backup_device(dev_id)
    ev = events()
    check("reinicio detectado en el respaldo", len(ev) == n + 1 and "se reinició" in ev[-1], ev[n:])

    from app.db import set_setting  # noqa: E402
    set_setting("health_alerts", "0")
    with SessionLocal() as db:
        d = db.get(Device, dev_id)
        old = json.loads(d.health)
        old.update(up=100 * D)
        d.health = json.dumps(old)
        db.commit()
    services.backup_device(dev_id)
    check("con los avisos apagados no avisa (pero guarda la salud)", len(events()) == n + 1)

    with SessionLocal() as db:
        v = H.view(db.get(Device, dev_id))
    check("la ficha: encendido, fuentes y ventiladores con fallas", v and v["up"] == "14 d 0 h" and v["psu_bad"] and v["fan_bad"], v)
finally:
    sim.terminate()

print("TODO OK" if not fails else f"FALLAS: {fails}")
sys.exit(1 if fails else 0)

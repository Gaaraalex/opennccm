"""Cambium cnPilot E-series: perfil propio con Enter «\\r», sin el U+200B de las líneas en blanco, y sus puertos.

Contra tests/fakecnpilot.py (se comporta como el e410 con firmware 3.11.4.1-r3): un respaldo de verdad con
services.backup_device, en una base nueva. También comprueba que con «generic» el mismo equipo falla como en el reporte,
para que la prueba no pase por casualidad.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

tmp = tempfile.mkdtemp()
os.environ["NCM_DATA_DIR"] = tmp
os.environ["NCM_KEY_FILE"] = os.path.join(tmp, "secret.key")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from app import porttable as pt, ports, services  # noqa: E402,E401
from app.crypto import decrypt, encrypt  # noqa: E402
from app.db import ConfigVersion, Credential, Device, SessionLocal, init_db, select  # noqa: E402
from app.drivers import PROFILE_MAP, telnet_supported  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


# ------------------------------------------------------------------ perfil y driver
from netmiko.ssh_dispatcher import CLASS_MAPPER  # noqa: E402

prof = PROFILE_MAP.get("cambium_cnpilot")
check("perfil «cambium_cnpilot» con «show config»", prof is not None and prof.backup == "show config" and prof.vendor == "Cambium")
check("Netmiko lo reconoce como device_type", "cambium_cnpilot" in CLASS_MAPPER)
check("solo SSH (no se ofrece Telnet sin probar)", not telnet_supported("cambium_cnpilot"))
cls = CLASS_MAPPER["cambium_cnpilot"]
check("el driver usa «\\r» como Enter por omisión", "default_enter" in cls.__init__.__code__.co_names
      or "\\r" in open(os.path.join(ROOT, "app/shell_drivers.py"), encoding="utf-8").read())

# ------------------------------------------------------------------ lector de puertos
REAL = "eth1   58-C1-7A-0F-FF-D8   UP   1000M   FULL   1500"
check("la línea del reporte con el lector genérico daba «sin enlace» (el fallo)",
      [p["s"] for p in pt.from_table("Interface  MAC                 Status  Speed  Duplex  MTU\n" + REAL + "\n")] == ["down"])
got = pt.cnpilot("Interface  MAC                 Status  Speed  Duplex  MTU\n" + REAL + "\n"
                 "eth2   58-C1-7A-0F-FF-D9   DOWN   0M   HALF   1500\n​\nbr0   58-C1-7A-0F-FF-DA   UP   1000M   FULL   1500\n")
check("eth1 «UP 1000M» queda con enlace a 1 Gbps", got and got[0]["n"] == "eth1" and got[0]["s"] == "up"
      and got[0]["sp"] == "1 Gbps", got)
check("eth2 «DOWN» queda sin enlace y sin velocidad", len(got) > 1 and got[1]["n"] == "eth2" and got[1]["s"] == "down"
      and got[1]["sp"] == "", got)
check("el puente br0 (virtual) no es un puerto físico", [p["n"] for p in got] == ["eth1", "eth2"], got)
check("el U+200B dentro de una fila no la rompe", pt.cnpilot("eth1​   58-C1-7A-0F-FF-D8   UP   1000M   FULL   1500")
      and pt.cnpilot(REAL.replace("UP", "UP​"))[0]["s"] == "up")
check("acepta la MAC con «:» y en minúsculas", pt.cnpilot("eth1  58:c1:7a:0f:ff:d8  up  100M  full  1500")[0]["sp"] == "100 Mbps")
check("una línea que no es de la tabla no inventa puertos", pt.cnpilot("% Unknown command: show interface\nE410#") == [])
check("puertos: primero «show interface» y después las de «generic»",
      ports.commands("cambium_cnpilot") == ["show interface"] + ports.GENERIC_FALLBACK)
lst, has = ports.parse(ports.MARK + "show interfaces status\n" + REAL + "\n", "cambium_cnpilot")
check("la tabla se lee venga de la orden que venga", has and lst[0]["s"] == "up", (lst, has))
lst, has = ports.parse(ports.MARK + "show interface\n" + REAL + "\n", "cambium_cnpilot")
check("ports.parse: eth1 con enlace y con estado de enlace", has and lst[0]["s"] == "up", (lst, has))
check("otros equipos siguen con el lector genérico", ports.commands("generic") == ports.GENERIC)

# ------------------------------------------------------------------ respaldo real contra el simulador
s = socket.socket()
s.bind(("127.0.0.1", 0))
PORT = s.getsockname()[1]
s.close()
sim = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fakecnpilot.py"), str(PORT)],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
try:
    sim.stdout.readline()  # «cnPilot simulado en …»
    init_db()
    with SessionLocal() as db:
        cred = Credential(name="cnpilot", username="admin", password_enc=encrypt("admin"), secret_enc=encrypt(""))
        db.add(cred)
        db.flush()
        db.add(Device(name="E410", host="127.0.0.1", port=PORT, protocol="ssh", device_type="cambium_cnpilot",
                      credential_id=cred.id, enabled=True))
        db.commit()
        ids = {d.name: d.id for d in db.scalars(select(Device))}

    t0 = time.time()
    r = services.backup_device(ids["E410"], "manual")
    with SessionLocal() as db:
        dev = db.get(Device, ids["E410"])
        v = db.scalars(select(ConfigVersion).where(ConfigVersion.device_id == dev.id)).first()
        cfg = decrypt(v.content_enc) if v else ""
        pj = json.loads(dev.ports or "{}")
        err = dev.last_error
    check("cambium_cnpilot: el respaldo se guarda", r == "first" and v is not None, (r, err))
    check("la configuración está completa (de la primera a la última línea)",
          "# cnPilot e410 configuration" in cfg and "hostname E410-PRUEBA" in cfg and "management-access ssh" in cfg, cfg[:200])
    check("sin U+200B en la configuración guardada", "​" not in cfg)
    check("sin el prompt ni el eco de la orden", "E410-PRUEBA(config)#" not in cfg and "show config" not in cfg, cfg[:120])
    check("puertos: eth1 con enlace a 1 Gbps, eth2 sin enlace",
          pj.get("status") and {p["n"]: (p["s"], p["sp"]) for p in pj.get("ports", [])}
          == {"eth1": ("up", "1 Gbps"), "eth2": ("down", "")}, pj)
    check("el respaldo no espera de más (menos de 60 s)", time.time() - t0 < 60, round(time.time() - t0))
    r2 = services.backup_device(ids["E410"], "manual")
    check("el segundo respaldo no ve cambios (sin U+200B ni basura variable)", r2 == "unchanged", r2)

    from netmiko import ConnectHandler
    c = ConnectHandler(device_type="generic", host="127.0.0.1", port=PORT, username="admin", password="admin",
                       conn_timeout=10)
    try:
        out = c.send_command("show config", read_timeout=8)
    except Exception as e:  # noqa: BLE001
        out = f"error: {type(e).__name__}"
    check("con «generic» el mismo equipo devuelve la salida vacía, como en el reporte (la prueba no pasa de casualidad)",
          "hostname" not in out, out[:80])
finally:
    sim.kill()

print("RESULTADO:", "TODO OK" if not FAILS else f"{len(FAILS)} FALLOS: {FAILS}")
sys.exit(1 if FAILS else 0)

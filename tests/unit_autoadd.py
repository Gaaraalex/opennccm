"""Alta automática desde el mapa (app/autoadd.py): deducir el perfil por lo que anuncia el vecino, elegir la IP, probar las
credenciales guardadas (la más usada primero, se para en la que entra), agregar el equipo y respaldarlo, no repetir uno
que ya está, no insistir con uno que no responde y no mostrar IP en la página (pedido del usuario)."""
import os
import socket
import subprocess
import sys
import tempfile
import time

tmp = tempfile.mkdtemp()
os.environ["NCM_DATA_DIR"] = tmp
os.environ["NCM_KEY_FILE"] = os.path.join(tmp, "secret.key")
os.environ.setdefault("NCM_USO_URL", "http://127.0.0.1:9/x")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from app import autoadd  # noqa: E402
from app.crypto import encrypt  # noqa: E402
from app.db import Credential, Device, SessionLocal, init_db  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# --- lo que anuncia el vecino -> perfiles a probar
G = autoadd.guess
check("MikroTik por LLDP/MNDP", G("MikroTik RouterOS 7.20 (stable)") == ["mikrotik_routeros"])
check("Cisco IOS (CDP)", G("cisco WS-C2960X-48FPD-L") == ["cisco_ios", "cisco_xe"])
check("Cisco IOS XE", G("Cisco IOS Software [Cupertino], Catalyst L3 Switch Software (CAT9K_IOSXE)")[0] == "cisco_xe")
check("NX-OS", G("Cisco Nexus Operating System (NX-OS) Software") == ["cisco_nxos"])
check("Junos", G("Juniper Networks, Inc. qfx5100-48s-6q Ethernet Switch, kernel JUNOS 19.4R1.10") == ["juniper_junos"])
check("EdgeSwitch", G("EdgeSwitch 24-Port 500W, 1.9.3") == ["ubiquiti_edgeswitch"])
check("airOS (LiteBeam)", G("LiteBeam 5AC Gen2") == ["ubiquiti_airos"])
check("Huawei VRP", G("Huawei Versatile Routing Platform Software VRP (R) software")[0] == "huawei")
check("EXOS", G("ExtremeXOS (X440G2-48p-10G4) version 31.7.1.4") == ["extreme_exos"])
check("VOSS", G("VSP-8284XSQ (8.10.0.0)") == ["extreme_vsp"])
check("SwitchOS: no se puede por SSH", G("MikroTik SwOS 2.17") == [])
check("cnPilot", G("cnPilot e410") == ["cambium_cnpilot"])
check("sin plataforma, por la familia del mapa", G("", "juniper") == ["juniper_junos"])
check("sin nada: se detecta", G("", "other") is None)

# --- la IP para entrar
check("IPv4 antes que IPv6", autoadd.best_ip(["2001:db8::5", "10.1.1.5"]) == "10.1.1.5")
check("nunca enlace local ni loopback", autoadd.best_ip(["fe80::1%ether1", "127.0.0.1", "169.254.3.3"]) == "")
check("una MAC no es IP", autoadd.best_ip(["00:11:22:33:44:55"]) == "")
check("el identificador no deja ver la IP", "10.1.1.5" not in autoadd.token("10.1.1.5") and len(autoadd.token("x")) == 12)

# --- contra un Cisco IOS simulado (admin/cisco)
init_db()
port = free_port()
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
        bad = Credential(name="otra-red", username="admin", password_enc=encrypt("incorrecta"))
        good = Credential(name="cisco-lab", username="admin", password_enc=encrypt("cisco"))
        db.add_all([bad, good])
        db.flush()
        for i in range(3):  # la credencial mala es la más usada: se prueba primero
            db.add(Device(name=f"OTRO-{i}", host=f"192.0.2.{10 + i}", device_type="cisco_ios", credential_id=bad.id,
                          enabled=False))
        db.commit()
        good_id, bad_id = good.id, bad.id
    creds = autoadd.credentials()
    check("credenciales: la más usada primero", [c["id"] for c in creds][:2] == [bad_id, good_id])

    t0 = time.time()
    r = autoadd.find_access("127.0.0.1", "cisco WS-C2960X-48FPD-L", "cisco", port=port)
    check("entra con la segunda credencial y reconoce Cisco IOS", r.get("ok") and r["key"] == "cisco_ios"
          and r["cred_id"] == good_id, r)
    check("toma el nombre del prompt", r.get("prompt") == "R1", r.get("prompt"))

    r = autoadd.find_access("127.0.0.1", "cisco", "cisco", creds=[c for c in creds if c["id"] == bad_id], port=port)
    check("solo credenciales malas: lo dice y no agrega", not r["ok"] and "credenciales" in r["why"], r)

    r = autoadd.find_access("127.0.0.1", "cisco", "cisco", port=free_port())
    check("no responde: no insiste", not r["ok"] and "No responde" in r["why"], r)

    r = autoadd.find_access("127.0.0.1", "MikroTik SwOS", "mikrotik", port=port)
    check("SwitchOS: a mano", not r["ok"] and "SwitchOS" in r["why"], r)

    autoadd.SSH_PORT = port
    row = {"name": "SW-Vecino", "host": "127.0.0.1", "platform": "cisco WS-C2960X-48FPD-L", "fam": "cisco"}
    autoadd.add_one(row, None, "admin")
    check("agregado y respaldado", row["st"] == "ok" and row["id"], row)
    with SessionLocal() as db:
        d = db.get(Device, row["id"])
        check("con el perfil, la credencial y el puerto que entraron",
              d.device_type == "cisco_ios" and d.credential_id == good_id and d.port == port and d.enabled, d.__dict__)
        check("primer respaldo hecho", d.last_status == "ok" and d.last_backup_at is not None, d.last_error)
    row2 = {"name": "SW-Vecino", "host": "127.0.0.1", "platform": "cisco", "fam": "cisco"}
    autoadd.add_one(row2, None, "admin")
    check("el mismo equipo otra vez: no se duplica", row2["st"] == "skip" and row2["id"] == row["id"], row2)

    # --- la página y el trabajo en segundo plano
    import json
    import threading

    import requests
    import uvicorn

    from app.crypto import hash_password
    from app.db import User
    from app.main import app
    with SessionLocal() as db:
        db.add(User(username="adm", password_hash=hash_password("Clave-12345"), role="admin"))
        db.add(User(username="lec", password_hash=hash_password("Clave-12345"), role="viewer"))
        db.delete(db.get(Device, row["id"]))  # el simulador vuelve a ser un equipo sin agregar
        # un equipo del mapa que no está en OpenNCCM, visto desde uno que sí
        db.add(Device(name="CORE", host="192.0.2.1", device_type="mikrotik_routeros", enabled=False,
                      neighbors=json.dumps([{"local_port": "ether3", "remote_name": "SW-NUEVO", "remote_ip": "127.0.0.1",
                                             "remote_port": "Gi0/1", "platform": "cisco WS-C2960X-48FPD-L"}])))
        db.commit()
    autoadd.LOOPBACK_OK = True  # el simulador está en 127.0.0.x
    wport = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=wport, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.2)
    W = f"http://127.0.0.1:{wport}"

    class C:  # requests con la dirección del servidor de prueba
        def __init__(self):
            self.s = requests.Session()

        def get(self, path, **kw):
            return self.s.get(W + path, **kw)

        def post(self, path, follow_redirects=True, **kw):
            return self.s.post(W + path, allow_redirects=follow_redirects, **kw)
    c = C()
    c.post("/login", data={"username": "adm", "password": "Clave-12345"})
    page = c.get("/reports/mapinv").text
    check("la página ofrece «Agregar los marcados»", "Agregar los marcados" in page and 'name="tok"' in page)
    check("la página no muestra la IP del vecino", "127.0.0.1" not in page)
    import re
    m = re.search(r'name="tok" value="([0-9a-f]{12})"', page)
    tok = m.group(1) if m else ""
    check("el equipo se marca por su identificador", bool(tok))
    r = c.post("/devices/autoadd", data={"tok": tok}, follow_redirects=False)
    check("lanzar el alta vuelve a la página", r.status_code == 303 and "/reports/mapinv" in r.headers["location"])
    j = None
    for _ in range(120):
        j = c.get("/devices/autoadd/job").json()["job"]
        if j and j["done"]:
            break
        time.sleep(0.5)
    check("el alta terminó", j and j["done"], j)
    row = j["rows"][0] if j else {}
    check("el avance no trae la IP", "host" not in row and "127.0.0.1" not in json.dumps(j))
    check("desde la página: agregado con su nombre del mapa", row.get("st") == "ok" and row.get("name") == "SW-NUEVO"
          and row.get("id"), row)
    check("cerrar el panel", c.post("/devices/autoadd/close", follow_redirects=False).status_code == 303
          and c.get("/devices/autoadd/job").json()["job"] is None)

    lec = C()
    lec.post("/login", data={"username": "lec", "password": "Clave-12345"})
    r = lec.post("/devices/autoadd", data={"host": "127.0.0.1"}, follow_redirects=False)
    check("un lector no puede agregar", r.status_code in (302, 303, 403) and "/reports/mapinv" not in r.headers.get("location", ""), r.status_code)
    check("un lector no ve las casillas", 'name="tok"' not in lec.get("/reports/mapinv").text)
    print(f"({time.time() - t0:.0f} s)")
finally:
    sim.terminate()

print("TODO OK" if not fails else f"FALLAS: {fails}")
sys.exit(1 if fails else 0)

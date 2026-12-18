"""Cambio de contraseñas en masa (app/pwrotate.py) contra equipos Cisco IOS simulados: la clave cambia y se comprueba con
una conexión nueva; un equipo que no toma la clave vuelve a la anterior (nunca queda sin acceso); con una credencial
compartida donde un equipo falla, los que cambiaron pasan a una credencial nueva y los demás siguen con la anterior; las
claves no aparecen en el avance, en Auditoría ni en la campana; y solo quien puede ver credenciales y enviar
configuraciones lo puede usar."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

tmp = tempfile.mkdtemp()
os.environ["NCM_DATA_DIR"] = tmp
os.environ["NCM_KEY_FILE"] = os.path.join(tmp, "secret.key")
os.environ.setdefault("NCM_USO_URL", "http://127.0.0.1:9/x")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

import paramiko  # noqa: E402

from app import pwrotate  # noqa: E402
from app.crypto import decrypt, encrypt, hash_password  # noqa: E402
from app.db import AuditLog, Credential, Device, Event, SessionLocal, User, init_db, select  # noqa: E402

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


def sim(*extra):
    port = free_port()
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "fakedev.py"), str(port), *extra],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            break
        except OSError:
            time.sleep(0.5)
    return p, port


def logs_in(port, pw):
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        c.connect("127.0.0.1", port, "admin", pw, look_for_keys=False, allow_agent=False, timeout=10)
        return True
    except paramiko.AuthenticationException:
        return False
    finally:
        c.close()


def wait_job():
    for _ in range(240):
        j = pwrotate.state()
        if j and j["done"]:
            return j
        time.sleep(0.5)
    return pwrotate.state()


# --- claves
for _ in range(50):
    g = pwrotate.generate()
    if pwrotate.problem(g):
        break
check("las claves generadas siempre sirven", pwrotate.problem(g) is None, g)
check("generadas: distintas cada vez", len({pwrotate.generate() for _ in range(20)}) == 20)
check("muy corta", pwrotate.problem("Ab1-cd") is not None)
check("con espacio o comillas", pwrotate.problem('Abcdef 12345"x') is not None)
check("con «?» (ayuda en la CLI de Cisco y Huawei)", pwrotate.problem("Abcdef12345?xy") is not None)
check("sin mayúsculas", pwrotate.problem("abcdefgh12345") is not None)
check("no coinciden", pwrotate.problem("Abcdefgh12345", "Abcdefgh12346") is not None)
check("una buena", pwrotate.problem("Nueva-Clave.2026x") is None)
check("soporte: MikroTik comprobado, Cisco soportado, ZTE no", (pwrotate.support("mikrotik_routeros"), pwrotate.support("cisco_ios"),
                                                               pwrotate.support("zte_olt")) == ("verified", "yes", "no"))

init_db()
s1, p1 = sim()
s2, p2 = sim("--pw-ignore")  # toma la orden pero no cambia la clave
s3, p3 = sim()
try:
    with SessionLocal() as db:
        solo = Credential(name="solo", username="admin", password_enc=encrypt("cisco"))
        terco = Credential(name="terco", username="admin", password_enc=encrypt("cisco"))
        mix = Credential(name="compartida", username="admin", password_enc=encrypt("cisco"))
        db.add_all([solo, terco, mix])
        db.flush()
        db.add(Device(name="R-SOLO", host="127.0.0.1", port=p1, device_type="cisco_ios", credential_id=solo.id))
        db.add(Device(name="R-TERCO", host="127.0.0.1", port=p2, device_type="cisco_ios", credential_id=terco.id))
        db.add(Device(name="R-BIEN", host="127.0.0.1", port=p3, device_type="cisco_ios", credential_id=mix.id))
        db.add(Device(name="R-APAGADO", host="127.0.0.1", port=free_port(), device_type="cisco_ios", credential_id=mix.id))
        db.add(Device(name="R-DESACT", host="192.0.2.9", device_type="cisco_ios", credential_id=mix.id, enabled=False))
        db.add(Device(name="OLT-ZTE", host="192.0.2.8", device_type="zte_olt", credential_id=mix.id))
        db.add(User(username="adm", password_hash=hash_password("Clave-12345"), role="admin"))
        db.add(User(username="lec", password_hash=hash_password("Clave-12345"), role="viewer"))
        db.commit()
        cid_solo, cid_terco, cid_mix = solo.id, terco.id, mix.id

    NEW1 = "Nueva-Clave.2026x"
    # --- 1) todo bien: la credencial queda con la clave nueva
    ok, why = pwrotate.start(cid_solo, NEW1, "adm")
    check("lanzar el cambio", ok, why)
    j = wait_job()
    check("cambiada y comprobada", j["rows"][0]["st"] == "ok", j["rows"])
    check("el equipo entra con la nueva y ya no con la anterior", logs_in(p1, NEW1) and not logs_in(p1, "cisco"))
    with SessionLocal() as db:
        check("la credencial quedó con la clave nueva", decrypt(db.get(Credential, cid_solo).password_enc) == NEW1)
    check("el resultado lo dice", "ya tiene la clave nueva" in j["result"], j["result"])
    check("el avance no trae claves", NEW1 not in json.dumps(j) and "cisco\"" not in json.dumps(j))
    from app import services
    with SessionLocal() as db:
        dev_solo = db.scalar(select(Device).where(Device.name == "R-SOLO")).id
    check("y el respaldo sigue funcionando con la credencial", services.backup_device(dev_solo) in ("first", "changed", "unchanged"))
    pwrotate.close()

    # --- 2) el equipo no toma la clave: vuelve a la anterior y la credencial no cambia
    ok, why = pwrotate.start(cid_terco, "Otra-Clave.2026y", "adm")
    j = wait_job()
    check("no entró con la nueva: se volvió a la anterior", j["rows"][0]["st"] == "reverted", j["rows"])
    check("el equipo sigue entrando con la anterior", logs_in(p2, "cisco"))
    with SessionLocal() as db:
        check("la credencial sigue con la anterior", decrypt(db.get(Credential, cid_terco).password_enc) == "cisco")
    pwrotate.close()

    # --- 3) credencial compartida: uno cambia, uno no responde, uno desactivado, uno no soportado
    NEW3 = "Tercera-Clave.2026z"
    ok, why = pwrotate.start(cid_mix, NEW3, "adm")
    j = wait_job()
    st = {r["name"]: r["st"] for r in j["rows"]}
    check("cada uno con su estado", st == {"R-BIEN": "ok", "R-APAGADO": "err", "R-DESACT": "skip", "OLT-ZTE": "skip"}, st)
    with SessionLocal() as db:
        bien = db.scalar(select(Device).where(Device.name == "R-BIEN"))
        apag = db.scalar(select(Device).where(Device.name == "R-APAGADO"))
        nueva = db.get(Credential, bien.credential_id)
        check("el que cambió pasó a una credencial nueva con la clave nueva",
              bien.credential_id != cid_mix and nueva.name.startswith("compartida · ") and decrypt(nueva.password_enc) == NEW3,
              (bien.credential_id, nueva.name))
        check("los demás siguen en la de siempre, con la anterior",
              apag.credential_id == cid_mix and decrypt(db.get(Credential, cid_mix).password_enc) == "cisco")
        ev = db.scalars(select(Event).where(Event.category == "Cambio de contraseñas")).all()
        aud = db.scalars(select(AuditLog)).all()
        txt = " ".join(e.message for e in ev) + " ".join(f"{a.action} {a.detail}" for a in aud)
    check("queda en la campana con lo que falló", any("R-APAGADO" in e.message for e in ev) and ev[-1].severity == "warning",
          [e.message for e in ev])
    check("ni la campana ni Auditoría tienen claves", NEW1 not in txt and NEW3 not in txt and "Otra-Clave" not in txt)
    check("no se puede lanzar otro con la misma clave que ya tiene", not pwrotate.start(cid_solo, NEW1, "adm")[0])
    pwrotate.close()

    # --- la pantalla y los permisos (la aplicación en este mismo proceso)
    import requests
    import uvicorn

    from app.main import app
    wport = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=wport, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.2)
    W = f"http://127.0.0.1:{wport}"
    a = requests.Session()
    a.post(W + "/login", data={"username": "adm", "password": "Clave-12345"})
    page = a.get(W + f"/credentials/{cid_mix}").text if False else a.get(W + "/credentials").text
    check("Credenciales ofrece «Cambiar en los equipos»", f"/credentials/{cid_mix}/rotate" in page)
    page = a.get(W + f"/credentials/{cid_mix}/rotate").text
    check("la pantalla lista los equipos y su soporte", "R-APAGADO" in page and "No soportado todavía" in page
          and "Cambiar en 1 equipos" in page, re.findall(r"Cambiar en \d+ equipos", page))
    g = a.post(W + "/credentials/rotate/generate").json()["pw"]
    check("«Generar una segura» da una clave válida", pwrotate.problem(g) is None)
    r = a.post(W + f"/credentials/{cid_solo}/rotate", data={"new_password": "corta", "new_password2": "corta", "confirm": "on", "accept_risk": "on"})
    check("una clave mala no lanza nada", pwrotate.state() is None and "12 a 64" in r.text)
    r = a.post(W + f"/credentials/{cid_solo}/rotate", data={"new_password": g, "new_password2": g, "accept_risk": "on"})
    check("sin la casilla de confirmación no lanza nada", pwrotate.state() is None)
    r = a.post(W + f"/credentials/{cid_solo}/rotate", data={"new_password": g, "new_password2": g, "confirm": "on"})
    check("sin aceptar el aviso no lanza nada", pwrotate.state() is None and "aceptar el aviso" in r.text)
    page = a.get(W + f"/credentials/{cid_mix}/rotate").text
    check("la pantalla avisa que no se probó con todos los equipos y pide aceptarlo",
          "no se probó con todos los equipos" in page and 'name="accept_risk"' in page and "antes de usarlo en equipos en producción" in page
          and re.search(r'<fieldset id="rot-fs" disabled', page))
    a.post(W + f"/credentials/{cid_solo}/rotate", data={"new_password": g, "new_password2": g, "confirm": "on", "accept_risk": "on"})
    j = None
    for _ in range(120):
        j = a.get(W + "/credentials/rotate/job").json()["job"]
        if j and j["done"]:
            break
        time.sleep(0.5)
    check("desde la pantalla: cambiada", j and j["rows"][0]["st"] == "ok" and logs_in(p1, g), j)
    check("el avance de la pantalla no trae la clave", g not in json.dumps(j))
    a.post(W + "/credentials/rotate/close")
    lec = requests.Session()
    lec.post(W + "/login", data={"username": "lec", "password": "Clave-12345"})
    r = lec.post(W + f"/credentials/{cid_solo}/rotate", data={"new_password": g + "A", "new_password2": g + "A", "confirm": "on", "accept_risk": "on"},
                 allow_redirects=False)
    check("un lector no puede", r.status_code in (302, 303, 403) and pwrotate.state() is None, r.status_code)
    check("un lector no puede generar claves", lec.post(W + "/credentials/rotate/generate", allow_redirects=False).status_code != 200)
finally:
    for p in (s1, s2, s3):
        p.terminate()

print("TODO OK" if not fails else f"FALLAS: {fails}")
sys.exit(1 if fails else 0)

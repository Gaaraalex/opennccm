"""Cambio de contraseñas y alta automática en un MikroTik real (RouterOS CHR de la CI, después de mikrotik_fw.py):
  * cambia la clave con «/password», comprueba con una conexión nueva y la credencial queda con la nueva;
  * un equipo que «no entra» con la nueva (se fuerza la comprobación) vuelve a la anterior con la sesión abierta;
  * la clave original vuelve al final;
  * el alta automática reconoce el segundo CHR como MikroTik RouterOS y entra con la credencial que sirve."""
import os
import sys
import tempfile

import paramiko

tmp = tempfile.mkdtemp()
os.environ["NCM_DATA_DIR"] = tmp
os.environ["NCM_KEY_FILE"] = os.path.join(tmp, "secret.key")
sys.path.insert(0, ".")
from app import autoadd, pwrotate  # noqa: E402
from app.crypto import decrypt, encrypt  # noqa: E402
from app.db import Credential, Device, SessionLocal, init_db  # noqa: E402

PORT, PASSWORD, VER = int(sys.argv[1]), sys.argv[2], sys.argv[3]
PORT2 = int(sys.argv[4]) if len(sys.argv) > 4 else 0
fails = []


def check(name, cond, extra=""):
    print(("OK   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def logs_in(pw, port=PORT):
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        c.connect("127.0.0.1", port, "admin", pw, look_for_keys=False, allow_agent=False, timeout=20)
        return True
    except paramiko.AuthenticationException:
        return False
    finally:
        c.close()


def run(cid, new):
    ok, why = pwrotate.start(cid, new, "ci")
    check(f"RouterOS {VER}: lanzar el cambio", ok, why)
    import time
    for _ in range(240):
        j = pwrotate.state()
        if j and j["done"]:
            break
        time.sleep(0.5)
    pwrotate.close()
    return j


init_db()
with SessionLocal() as db:
    cred = Credential(name="chr", username="admin", password_enc=encrypt(PASSWORD))
    db.add(cred)
    db.flush()
    db.add(Device(name=f"CHR-{VER}", host="127.0.0.1", port=PORT, device_type="mikrotik_routeros", credential_id=cred.id))
    db.commit()
    cid = cred.id

NEW = "Rotada-CHR.2026a"
j = run(cid, NEW)
check(f"RouterOS {VER}: clave cambiada y comprobada", j["rows"][0]["st"] == "ok", j["rows"])
check(f"RouterOS {VER}: entra con la nueva y no con la anterior", logs_in(NEW) and not logs_in(PASSWORD))
with SessionLocal() as db:
    check(f"RouterOS {VER}: la credencial tiene la nueva", decrypt(db.get(Credential, cid).password_enc) == NEW)

real_verify = pwrotate._verify
calls = []


def fake_verify(dev, cred, pw):  # la primera comprobación (la clave nueva) «no entra»
    calls.append(pw)
    return False if len(calls) == 1 else real_verify(dev, cred, pw)


pwrotate._verify = fake_verify
j = run(cid, "Nunca-Queda.2026b")
pwrotate._verify = real_verify
check(f"RouterOS {VER}: sin entrar con la nueva, vuelve a la anterior", j["rows"][0]["st"] == "reverted", j["rows"])
check(f"RouterOS {VER}: el equipo sigue con la anterior", logs_in(NEW) and not logs_in("Nunca-Queda.2026b"))

j = run(cid, PASSWORD)
check(f"RouterOS {VER}: vuelve la clave original", j["rows"][0]["st"] == "ok" and logs_in(PASSWORD), j["rows"])

if PORT2:
    with SessionLocal() as db:
        db.add(Credential(name="otra", username="admin", password_enc=encrypt("no-es-esta-2026")))
        db.commit()
    creds = [c for c in autoadd.credentials()]
    creds.sort(key=lambda c: c["name"] != "otra")  # la mala primero
    r = autoadd.find_access("127.0.0.1", "MikroTik RouterOS", "mikrotik", creds=creds, port=PORT2)
    with SessionLocal() as db:
        used = db.get(Credential, r["cred_id"]) if r.get("cred_id") else None
        used_pw = decrypt(used.password_enc) if used else None
    # la credencial elegida es la primera que entró (en RouterOS 6 el segundo CHR puede aceptar más de una)
    check(f"RouterOS {VER}: alta automática reconoce el CHR y la credencial elegida entra de verdad",
          r.get("ok") and r["key"] == "mikrotik_routeros" and used_pw is not None and logs_in(used_pw, PORT2), r)
    r = autoadd.find_access("127.0.0.1", "", "other", creds=creds, port=PORT2)
    check(f"RouterOS {VER}: sin plataforma, la detección no confunde el equipo", r.get("ok") is False or r.get("key") == "mikrotik_routeros", r)

print("TODO OK" if not fails else f"FALLAS: {fails}")
sys.exit(1 if fails else 0)

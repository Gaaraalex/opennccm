"""Alta automática de los equipos que se ven en el mapa (Informes › Equipos del mapa y la ficha de un vecino del mapa).

Por cada equipo marcado: la IP que anunció por LLDP/CDP/MNDP, el tipo que se deduce de lo que anuncia (o, si no dice
nada útil, la detección de Netmiko) y las credenciales guardadas, de la más usada a la menos usada, hasta que una
entra. Con la que entra se comprueba que el perfil es el correcto (la primera orden de su inventario no da error), se
agrega el equipo a Dispositivos y se hace su primer respaldo, que deja programados los siguientes como en cualquier
alta. Nada se escribe en el equipo: solo se entra y se leen órdenes «show».

Para no bloquear cuentas por intentos fallidos se prueban como mucho MAX_CREDS credenciales por equipo y se para en
la primera que entra. Si el equipo no responde por SSH (ni por Telnet, si su perfil lo admite) no se insiste.

Corre en el servidor, de a CONC a la vez; la página consulta /devices/autoadd/job cada 2 s y muestra cada equipo:
en cola, probando, agregado (con enlace a su ficha) o el motivo por el que no se pudo. Solo hay un alta a la vez."""
from __future__ import annotations

import hashlib
import ipaddress
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from . import services
from .crypto import decrypt
from .db import Credential, Device, DeviceGroup, SessionLocal
from .drivers import PROFILE_MAP, get_profile, telnet_supported
from .errors import short_error
from .i18n import _, _f

MAX_CREDS = 5
CONC = 4
SSH_PORT = 22  # las pruebas lo cambian (simuladores en otro puerto)
LOOPBACK_OK = False  # solo las pruebas (simuladores en 127.0.0.x)
_lock = threading.Lock()
_job: dict | None = None

# lo que anuncia el vecino (plataforma, descripción) -> perfiles a probar, en orden
GUESS = [
    (r"\bswos\b|switchos|\bcss\d", []),  # SwitchOS: sin SSH, se agrega a mano (respaldo por HTTP)
    (r"routeros|mikrotik", ["mikrotik_routeros"]),
    (r"edge ?switch|\bes-\d", ["ubiquiti_edgeswitch"]),
    (r"edge ?router|edgeos|\ber-\d", ["ubiquiti_edgerouter"]),
    (r"unifi ?switch|\busw\b|\busw-|\bus-?(?:8|16|24|48)\b", ["ubiquiti_unifiswitch"]),
    (r"airfiber|\baf-?\d", ["ubiquiti_airfiber"]),
    (r"air ?os|airmax|litebeam|nanostation|nanobeam|powerbeam|rocket|prism|\bltu|\bloco|bullet|isostation",
     ["ubiquiti_airos"]),
    (r"junos|juniper", ["juniper_junos"]),
    (r"nx-?os|nexus", ["cisco_nxos"]),
    (r"ios[- ]?xr", ["cisco_xr"]),
    (r"ios[- ]?xe|catalyst ?[89]\d{3}|\bc[89]\d{3}", ["cisco_xe", "cisco_ios"]),
    (r"cisco", ["cisco_ios", "cisco_xe"]),
    (r"\bvrp\b|huawei", ["huawei", "huawei_vrpv8"]),
    (r"\bvoss\b|fabric engine|\bvsp[- ]?\d", ["extreme_vsp"]),
    (r"exos|extremexos|extreme networks|summit", ["extreme_exos"]),
    (r"arubaos-cx|aos-cx", ["aruba_aoscx"]),
    (r"procurve|aruba|hewlett|\bhpe?\b", ["hp_procurve", "aruba_osswitch"]),
    (r"arista", ["arista_eos"]),
    (r"fortigate|fortios|fortinet", ["fortinet"]),
    (r"cnpilot", ["cambium_cnpilot"]),
    (r"zxros|\bzte\b", ["zte_zxros"]),
    (r"ubuntu", ["ubuntu_server", "linux"]),
    (r"linux|debian", ["linux"]),
]
_GUESS = [(re.compile(rx, re.I), keys) for rx, keys in GUESS]
FAMILY_DEFAULT = {"mikrotik": ["mikrotik_routeros"], "ubiquiti": ["ubiquiti_edgeswitch", "ubiquiti_airos"],
                  "juniper": ["juniper_junos"], "cisco": ["cisco_ios", "cisco_xe"], "huawei": ["huawei"],
                  "aruba": ["hp_procurve"], "extreme": ["extreme_exos"]}


def guess(platform: str, fam: str = "") -> list[str] | None:
    """Perfiles a probar por lo que anuncia el equipo. [] = no se puede por SSH; None = no se sabe (detectar)."""
    for rx, keys in _GUESS:
        if rx.search(platform or ""):
            return [k for k in keys if k in PROFILE_MAP]
    return FAMILY_DEFAULT.get(fam or "")


def best_ip(addrs: list[str]) -> str:
    """La dirección para entrar: IPv4 primero; nunca una de enlace local, de loopback ni sin especificar."""
    good = []
    for a in addrs:
        try:
            ip = ipaddress.ip_address((a or "").strip().split("%")[0])
        except ValueError:
            continue
        if ip.is_link_local or (ip.is_loopback and not LOOPBACK_OK) or ip.is_unspecified or ip.is_multicast:
            continue
        good.append(ip)
    good.sort(key=lambda i: i.version)
    return str(good[0]) if good else ""


def token(key: str) -> str:
    """Identificador del equipo en la página (no deja ver su IP ni su MAC)."""
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def credentials() -> list[dict]:
    """Las credenciales guardadas, de la que más equipos usan a la que menos (las primeras MAX_CREDS)."""
    with SessionLocal() as db:
        used = dict(db.execute(select(Device.credential_id, func.count()).group_by(Device.credential_id)).all())
        creds = list(db.scalars(select(Credential)))
        creds.sort(key=lambda c: (-used.get(c.id, 0), c.name.lower()))
        return [{"id": c.id, "name": c.name, "username": c.username, "password_enc": c.password_enc,
                 "secret_enc": c.secret_enc} for c in creds[:MAX_CREDS]]


class _Fail(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind  # auth | unreachable | profile


def _probe(host: str, port: int, protocol: str, key: str, cred: dict) -> tuple[str, str]:
    """Entra con ese perfil y esa credencial y lee la primera orden del inventario. Devuelve (prompt, inventario)."""
    from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException
    c = Credential(name=cred["name"], username=cred["username"], password_enc=cred["password_enc"],
                   secret_enc=cred["secret_enc"])
    dev = Device(name=host, host=host, port=port, protocol=protocol, device_type=key, enabled=True)
    dev.credential = c
    prof = get_profile(key)
    try:
        with services.connect(dev) as conn:
            prompt = (getattr(conn, "base_prompt", "") or "").strip()
            first = (prof.inventory or "").split("\n")[0].strip()
            out = conn.send_command(first, read_timeout=40) if first else ""
    except NetmikoAuthenticationException as e:
        raise _Fail("auth", str(e)) from e
    except NetmikoTimeoutException as e:
        raise _Fail("unreachable", str(e)) from e
    except Exception as e:  # noqa: BLE001 - perfil equivocado (otro prompt, otra CLI) o equipo que corta
        low = str(e).lower()
        if "authentication" in low or "auth fail" in low or "permission denied" in low:
            raise _Fail("auth", str(e)) from e
        raise _Fail("profile", str(e)) from e
    if out and services.device_error(out):
        raise _Fail("profile", out.strip()[:200])
    return prompt, out


def _detect(host: str, port: int, cred: dict) -> str | None:
    """Detección de Netmiko (entra y prueba órdenes de cada fabricante) cuando lo que anuncia no dice qué es."""
    from netmiko import SSHDetect
    from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException
    try:
        found = SSHDetect(device_type="autodetect", host=host, port=port, username=cred["username"],
                          password=decrypt(cred["password_enc"]) if cred["password_enc"] else "",
                          conn_timeout=15, auth_timeout=20, banner_timeout=20).autodetect()
    except NetmikoAuthenticationException as e:
        raise _Fail("auth", str(e)) from e
    except NetmikoTimeoutException as e:
        raise _Fail("unreachable", str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise _Fail("profile", str(e)) from e
    return found if found in PROFILE_MAP else None


def find_access(host: str, platform: str, fam: str, creds: list[dict] | None = None, port: int | None = None) -> dict:
    """Prueba perfiles y credenciales. {"ok": True, "key", "cred_id", "protocol", "port", "prompt"} o
    {"ok": False, "why"}."""
    keys = guess(platform, fam)
    if keys == []:
        return {"ok": False, "why": _("Es un MikroTik SwitchOS: no tiene SSH. Agréguelo a mano (respaldo por HTTP).")}
    creds = credentials() if creds is None else creds
    if not creds:
        return {"ok": False, "why": _("No hay credenciales guardadas: cree una en Credenciales.")}
    protocol, port = "ssh", port or SSH_PORT
    if not services._port_open(host, port, timeout=5):
        if keys and any(telnet_supported(k) for k in keys) and services._port_open(host, 23, timeout=5):
            protocol, port = "telnet", 23
            keys = [k for k in keys if telnet_supported(k)]
        else:
            return {"ok": False, "why": _f("No responde por SSH (puerto {0}).", port)}
    tried_auth = 0
    if keys is None:  # no se sabe qué es: detección de Netmiko con cada credencial
        if protocol != "ssh":
            return {"ok": False, "why": _("No se reconoció qué equipo es. Agréguelo a mano.")}
        for cred in creds:
            try:
                key = _detect(host, port, cred)
            except _Fail as f:
                if f.kind == "auth":
                    tried_auth += 1
                    continue
                if f.kind == "unreachable":
                    return {"ok": False, "why": _("No responde por SSH.")}
                return {"ok": False, "why": _("No se reconoció qué equipo es. Agréguelo a mano.")}
            if not key:
                return {"ok": False, "why": _("Entró, pero no se reconoció qué equipo es. Agréguelo a mano.")}
            keys = [key]
            creds = [cred]  # ya se sabe cuál entra
            break
        else:
            return {"ok": False, "why": _f("Ninguna de las {0} credenciales guardadas entró.", tried_auth)}
    good = None  # credencial que ya entró con algún perfil
    last = ""
    for key in keys:
        for cred in ([good] if good else creds):
            try:
                prompt, _out = _probe(host, port, protocol, key, cred)
            except _Fail as f:
                last = str(f)
                if f.kind == "auth":
                    tried_auth += 1
                    continue
                if f.kind == "unreachable":
                    return {"ok": False, "why": _("No responde por SSH.") if protocol == "ssh" else _("No responde por Telnet.")}
                good = cred  # entró, pero el perfil no es: el siguiente perfil con esta misma credencial
                break
            return {"ok": True, "key": key, "cred_id": cred["id"], "protocol": protocol, "port": port, "prompt": prompt}
        if good is None and tried_auth >= len(creds):
            return {"ok": False, "why": _f("Ninguna de las {0} credenciales guardadas entró.", len(creds))}
    services.log.info("alta automática %s: ningún perfil sirvió (%s)", host, last[:200])
    return {"ok": False, "why": _("Entró, pero ningún perfil leyó bien el equipo. Agréguelo a mano y elija el tipo.")}


def _clean_name(name: str, prompt: str, host: str) -> str:
    n = (name or "").strip()
    if not n or n.startswith(_("Sin nombre")):
        n = re.sub(r"^\[?[\w.-]*@|[\]#>$%: ]+$", "", prompt or "").strip() or host
    return n[:64]


def add_one(row: dict, group_id: int | None, username: str) -> None:
    """Agrega un equipo (row: name, host, platform, fam) y hace su primer respaldo. Deja el resultado en row."""
    with SessionLocal() as db:
        dup = db.scalar(select(Device).where(func.lower(Device.host) == row["host"].lower(), Device.retired_at.is_(None)))
        if dup is not None:
            row.update(st="skip", why=_f("Ya está en Dispositivos como «{0}».", dup.name), id=dup.id)
            return
    res = find_access(row["host"], row.get("platform", ""), row.get("fam", ""), port=row.get("port"))
    if not res["ok"]:
        row.update(st="err", why=res["why"])
        return
    with _lock:
        row["step"] = _("Agregando y respaldando…")
    with SessionLocal() as db:
        name = _clean_name(row.get("name", ""), res.get("prompt", ""), row["host"])
        taken = {n.lower() for n in db.scalars(select(Device.name))}
        base, i = name, 2
        while name.lower() in taken:
            name, i = f"{base[:58]} ({i})", i + 1
        dev = Device(name=name, host=row["host"], port=res["port"], protocol=res["protocol"], device_type=res["key"],
                     credential_id=res["cred_id"], group_id=group_id, enabled=True)
        db.add(dev)
        db.commit()
        dev_id = dev.id
    from .db import audit
    audit(username, "device_autoadd", f"{name} {row['host']} {res['key']}")
    try:
        out = services.backup_device(dev_id, "manual", username)
    except Exception as e:  # noqa: BLE001
        out = "error"
        services.log.warning("alta automática %s: %s", name, e)
    with SessionLocal() as db:
        d = db.get(Device, dev_id)
        err = (d.last_error or "") if d else ""
    row.update(id=dev_id, name=name, prof=get_profile(res["key"]).label,
               st="ok" if out not in ("error", "missing", "busy") else "warn",
               why="" if out not in ("error", "missing", "busy") else
               _f("Se agregó, pero el primer respaldo falló: {0}", short_error(err) or out))


def state() -> dict | None:
    with _lock:
        if _job is None:
            return None
        j = dict(_job)
        j["rows"] = [dict(r) for r in _job["rows"]]
    j["n"] = {k: sum(1 for r in j["rows"] if r["st"] == k) for k in ("q", "run", "ok", "warn", "skip", "err")}
    j["done"] = j["ended"] is not None
    return j


def start(rows: list[dict], group_id: int | None, username: str) -> tuple[bool, dict | None]:
    """rows: [{"name", "host", "platform", "fam"}]. (False, el que corre) si ya hay un alta en curso."""
    global _job
    with _lock:
        if _job is not None and _job["ended"] is None:
            return False, None
        _job = {"id": int(time.time() * 1000), "user": username, "started": time.time(), "ended": None,
                "rows": [dict(r, st="q", step="", why="", id=None) for r in rows]}
        job = _job
    threading.Thread(target=_run, args=(job, group_id), name="ncm-autoadd", daemon=True).start()
    return True, state()


def _one(job: dict, row: dict, group_id: int | None) -> None:
    with _lock:
        row["st"], row["step"] = "run", _("Probando credenciales…")
    try:
        add_one(row, group_id, job["user"])
    except Exception as e:  # noqa: BLE001
        services.log.warning("alta automática %s: %s", row.get("host"), e)
        row.update(st="err", why=short_error(str(e)) or str(e)[:200])
    with _lock:
        row["step"] = ""


def _run(job: dict, group_id: int | None) -> None:
    with ThreadPoolExecutor(max_workers=CONC, thread_name_prefix="ncm-autoadd") as pool:
        list(pool.map(lambda r: _one(job, r, group_id), job["rows"]))
    with _lock:
        job["ended"] = time.time()
    n_ok = sum(1 for r in job["rows"] if r["st"] in ("ok", "warn"))
    n_err = sum(1 for r in job["rows"] if r["st"] == "err")
    services.add_event("info", "Alta desde el mapa",
                       _f("Alta desde el mapa: {0} agregados, {1} sin agregar.", n_ok, n_err), notify=False)


def close() -> None:
    global _job
    with _lock:
        if _job is not None and _job["ended"] is not None:
            _job = None


def group_choices() -> list[tuple[int, str]]:
    with SessionLocal() as db:
        return [(g.id, g.name) for g in db.scalars(select(DeviceGroup).order_by(DeviceGroup.name))]

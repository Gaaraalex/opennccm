"""Cambio de contraseñas en masa (Credenciales › «Cambiar la contraseña en los equipos»).

Se elige una credencial y la clave nueva (o se genera una). En cada equipo que usa esa credencial:
1. se entra con la clave actual y esa sesión queda abierta hasta el final;
2. se pone la clave nueva al mismo usuario con la orden de su fabricante (y se guarda, si el equipo lo necesita);
3. se abre una conexión NUEVA con la clave nueva para comprobar que entra;
4. si no entra, con la sesión que quedó abierta se vuelve a poner la clave anterior: el equipo nunca queda sin acceso.

Al terminar: si todos los equipos de la credencial cambiaron, la credencial pasa a tener la clave nueva. Si alguno no
(falló, no respondía, estaba desactivado o su fabricante no está soportado), los que cambiaron pasan a una credencial
nueva («NOMBRE · fecha») con la clave nueva y los demás quedan en la credencial de siempre, con la clave anterior.
Queda todo en Auditoría y en la campana (con aviso si algo falló). Las claves nunca se escriben en el registro, en
Auditoría ni en la pantalla del avance.

Fabricantes: VENDORS. Comprobado en equipos reales: VERIFIED (los demás, con simuladores en las pruebas)."""
from __future__ import annotations

import re
import secrets
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from . import services
from .crypto import decrypt, encrypt
from .db import Credential, Device, SessionLocal, audit, now
from .drivers import get_profile
from .errors import short_error
from .i18n import N_, _, _f

CONC = 4
VERIFIED = {"mikrotik_routeros"}
ALLOWED = re.compile(r"^[A-Za-z0-9._@%+=*:,-]{12,64}$")
_lock = threading.Lock()
_job: dict | None = None


class RotateError(Exception):
    pass


def generate(n: int = 20) -> str:
    """Una clave segura que sirve en todos los fabricantes (sin espacios, comillas, «?», «$» ni «\\»)."""
    sym = "-_.@%+="
    alphabet = string.ascii_letters + string.digits + sym
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw)
                and any(c in sym for c in pw) and pw[0].isalnum()):
            return pw


def problem(pw: str, again: str | None = None) -> str | None:
    """Por qué no sirve esa clave (o None)."""
    if again is not None and pw != again:
        return _("Las dos claves no coinciden.")
    if not ALLOWED.match(pw or ""):
        return _("La clave debe tener de 12 a 64 caracteres: letras, números y . _ @ % + = * : , - (sin espacios, comillas ni «?», que algunos equipos no aceptan).")  # noqa: E501
    if not (re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw)):
        return _("La clave debe tener minúsculas, mayúsculas y números (algunos equipos rechazan las simples).")
    return None


def _bad(out: str) -> bool:
    return bool(re.search(r"(?im)^\s*%|\binvalid\b|\berror\b|\bfailure\b|bad command|syntax error|not found|unknown", out or ""))


# ------------------------------------------------------------------ cada fabricante: comprobar, poner la clave
class _MikroTik:
    @staticmethod
    def check(conn, user):
        out = conn.send_command(f':put [:len [/user find name="{user}"]]')
        if not re.search(r"(?m)^\s*1\s*$", out or ""):
            raise RotateError(_f("El usuario «{0}» no es un usuario local del equipo.", user))

    @staticmethod
    def put(conn, user, old, new):
        out = conn.send_command(f'/password old-password="{old}" new-password="{new}" confirm-new-password="{new}"')
        if _bad(out):  # sin «/password» (o lo rechaza): el usuario por su nombre
            out = conn.send_command(f'/user set [find name="{user}"] password="{new}"')
            if _bad(out):
                raise RotateError(_("El equipo rechazó la orden para cambiar la clave."))


class _CiscoIOS:
    @staticmethod
    def _line(conn, user):
        line = conn.send_command(f"show running-config | include ^username {user} ")
        m = re.search(rf"(?m)^username {re.escape(user)} (?:privilege (\d+) )?(?:\S.*? )?(secret|password) ", line or "")
        if not m:
            raise RotateError(_f("El usuario «{0}» no es un usuario local del equipo (¿AAA/TACACS?).", user))
        return m.group(1), m.group(2)

    @classmethod
    def check(cls, conn, user):
        cls._line(conn, user)

    @classmethod
    def put(cls, conn, user, old, new):
        priv, kind = cls._line(conn, user)
        out = conn.send_config_set([f"username {user}" + (f" privilege {priv}" if priv else "") + f" {kind} {new}"])
        if _bad(out):
            raise RotateError(_("El equipo rechazó la orden para cambiar la clave."))
        conn.save_config()


class _Junos:
    @staticmethod
    def _path(user):
        return "system root-authentication" if user == "root" else f"system login user {user} authentication"

    @staticmethod
    def check(conn, user):
        if user != "root" and not (conn.send_command(f"show configuration system login user {user}") or "").strip():
            raise RotateError(_f("El usuario «{0}» no es un usuario local del equipo.", user))

    @classmethod
    def put(cls, conn, user, old, new):
        conn.config_mode()
        try:
            out = conn.send_command_timing(f"set {cls._path(user)} plain-text-password")
            out += conn.send_command_timing(new)
            out += conn.send_command_timing(new)
            if _bad(out):
                raise RotateError(_("El equipo rechazó la clave nueva."))
            conn.commit(comment="OpenNCCM: cambio de contraseña")
        except Exception:
            try:
                conn.send_command_timing("rollback 0")
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            try:
                conn.exit_config_mode()
            except Exception:  # noqa: BLE001
                pass


class _Huawei:
    @staticmethod
    def check(conn, user):
        out = conn.send_command(f"display local-user username {user}")
        if _bad(out) or user not in (out or ""):
            raise RotateError(_f("El usuario «{0}» no es un usuario local del equipo.", user))

    @staticmethod
    def put(conn, user, old, new):
        out = conn.send_config_set(["aaa", f"local-user {user} password irreversible-cipher {new}", "quit"])
        if _bad(out):  # VRP más viejos: «cipher»
            out = conn.send_config_set(["aaa", f"local-user {user} password cipher {new}", "quit"])
            if _bad(out):
                raise RotateError(_("El equipo rechazó la orden para cambiar la clave."))
        conn.save_config()


VENDORS = {"mikrotik_routeros": _MikroTik, "cisco_ios": _CiscoIOS, "cisco_xe": _CiscoIOS, "juniper_junos": _Junos,
           "huawei": _Huawei, "huawei_vrpv8": _Huawei}


def support(device_type: str) -> str:
    """«verified» (probado en un equipo real), «yes» (con simuladores) o «no»."""
    return "verified" if device_type in VERIFIED else "yes" if device_type in VENDORS else "no"


# ------------------------------------------------------------------ un equipo
def _dev_with(dev: Device, cred: Credential, password: str) -> Device:
    """Una copia del equipo (sin guardar) que entra con otra clave."""
    c = Credential(name=cred.name, username=cred.username, password_enc=encrypt(password), secret_enc=cred.secret_enc)
    d = Device(name=dev.name, host=dev.host, port=dev.port, protocol=dev.protocol, device_type=dev.device_type, enabled=True)
    d.credential = c
    return d


def _verify(dev: Device, cred: Credential, password: str) -> bool:
    """¿Entra una conexión nueva con esa clave?"""
    try:
        with services.connect(_dev_with(dev, cred, password)) as conn:
            conn.find_prompt()
        return True
    except Exception as e:  # noqa: BLE001
        services.log.info("cambio de contraseña: %s no entró con la clave nueva: %s", dev.name, short_error(str(e)))
        return False


def change_one(dev: Device, cred: Credential, old: str, new: str) -> tuple[str, str]:
    """("ok", "") | ("reverted", motivo) | ("err", motivo). La clave anterior queda puesta salvo en «ok»."""
    vendor = VENDORS.get(dev.device_type)
    if vendor is None:
        return "skip", _("Este tipo de equipo todavía no está soportado.")
    user = cred.username
    try:
        conn = services.connect(_dev_with(dev, cred, old))
    except Exception as e:  # noqa: BLE001
        return "err", _f("No se pudo entrar con la clave actual: {0}", short_error(str(e)))
    try:
        try:
            vendor.check(conn, user)
            vendor.put(conn, user, old, new)
        except RotateError as e:
            return "err", str(e)
        except Exception as e:  # noqa: BLE001
            return "err", _f("No se pudo cambiar: {0}", short_error(str(e)))
        if _verify(dev, cred, new):
            return "ok", ""
        # no entra con la nueva: se vuelve a la anterior con la sesión que sigue abierta
        try:
            vendor.put(conn, user, new, old)
        except Exception as e:  # noqa: BLE001
            services.log.warning("cambio de contraseña: %s no volvió a la clave anterior: %s", dev.name, e)
        if _verify(dev, cred, old):
            return "reverted", _("No entró con la clave nueva: se volvió a poner la anterior.")
        return "err", _("No entró con la clave nueva y no se pudo comprobar que volvió la anterior. Revise el equipo.")
    finally:
        try:
            conn.disconnect()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ el trabajo completo
def devices_of(cid: int) -> list[dict]:
    with SessionLocal() as db:
        out = []
        for d in db.scalars(select(Device).where(Device.credential_id == cid, Device.retired_at.is_(None)).order_by(Device.name)):
            sup = support(d.device_type)
            out.append({"id": d.id, "name": d.name, "prof": get_profile(d.device_type).label, "support": sup,
                        "enabled": bool(d.enabled), "will": bool(d.enabled) and sup != "no"})
        return out


def state() -> dict | None:
    with _lock:
        if _job is None:
            return None
        j = {k: v for k, v in _job.items() if k not in ("new", "old")}
        j["rows"] = [dict(r) for r in _job["rows"]]
    j["n"] = {k: sum(1 for r in j["rows"] if r["st"] == k) for k in ("q", "run", "ok", "reverted", "err", "skip")}
    j["done"] = j["ended"] is not None
    return j


def start(cid: int, new: str, username: str) -> tuple[bool, str]:
    global _job
    with SessionLocal() as db:
        cred = db.get(Credential, cid)
        if cred is None:
            return False, _("La credencial ya no existe.")
        old = decrypt(cred.password_enc) if cred.password_enc else ""
        cname = cred.name
    if new == old:
        return False, _("La clave nueva es igual a la actual.")
    rows = [dict(r, st="q" if r["will"] else "skip", why="" if r["will"] else
                 (_("Está desactivado: no se toca.") if not r["enabled"] else _("Este tipo de equipo todavía no está soportado.")))
            for r in devices_of(cid)]
    if not any(r["will"] for r in rows):
        return False, _("Ningún equipo de esta credencial se puede cambiar.")
    with _lock:
        if _job is not None and _job["ended"] is None:
            return False, _("Ya hay un cambio de contraseñas en curso: espere a que termine.")
        _job = {"id": int(time.time() * 1000), "user": username, "cid": cid, "cred": cname, "started": time.time(),
                "ended": None, "rows": rows, "old": old, "new": new, "result": ""}
        job = _job
    audit(username, "cred_rotate_start", f"{cname}: {sum(1 for r in rows if r['will'])} equipos")
    threading.Thread(target=_run, args=(job,), name="ncm-pwrotate", daemon=True).start()
    return True, ""


def _one(job: dict, row: dict) -> None:
    with _lock:
        row["st"] = "run"
    lock = services.device_lock(row["id"])
    if not lock.acquire(timeout=600):
        row.update(st="err", why=_("El equipo estaba ocupado con otra tarea."))
        return
    try:
        with SessionLocal() as db:
            dev = db.get(Device, row["id"])
            cred = db.get(Credential, job["cid"])
            db.expunge(dev)
            db.expunge(cred)
        st, why = change_one(dev, cred, job["old"], job["new"])
    except Exception as e:  # noqa: BLE001
        st, why = "err", short_error(str(e)) or str(e)[:200]
    finally:
        lock.release()
    with _lock:
        row.update(st=st, why=why)


def _run(job: dict) -> None:
    rows = [r for r in job["rows"] if r["st"] == "q"]
    with ThreadPoolExecutor(max_workers=CONC, thread_name_prefix="ncm-pwrotate") as pool:
        list(pool.map(lambda r: _one(job, r), rows))
    ok_ids = [r["id"] for r in job["rows"] if r["st"] == "ok"]
    rest = [r for r in job["rows"] if r["st"] != "ok"]
    result, sev = "", "info"
    with SessionLocal() as db:
        cred = db.get(Credential, job["cid"])
        if not ok_ids:
            result = N_("Ningún equipo cambió: la credencial sigue con la clave anterior.")
            sev = "warning"
        elif not rest:
            cred.password_enc = encrypt(job["new"])
            result = _f("Todos los equipos cambiaron: la credencial «{0}» ya tiene la clave nueva.", cred.name)
        else:
            base = f"{cred.name} · {now():%Y-%m-%d}"[:60]
            name, i = base, 2
            while db.scalar(select(Credential).where(Credential.name == name)) is not None:
                name, i = f"{base[:56]} ({i})", i + 1
            nc = Credential(name=name, username=cred.username, password_enc=encrypt(job["new"]), secret_enc=cred.secret_enc)
            db.add(nc)
            db.flush()
            for d in db.scalars(select(Device).where(Device.id.in_(ok_ids))):
                d.credential_id = nc.id
            result = _f("{0} equipos cambiaron y pasaron a la credencial nueva «{1}»; los otros {2} siguen en «{3}» con la clave anterior.",  # noqa: E501
                        len(ok_ids), name, len(rest), cred.name)
            sev = "warning"
        db.commit()
    with _lock:
        job["result"] = result
        job["ended"] = time.time()
        job["old"] = job["new"] = None  # las claves no quedan en memoria
    n_err = sum(1 for r in job["rows"] if r["st"] in ("err", "reverted"))
    audit(job["user"], "cred_rotate", f"{job['cred']}: {len(ok_ids)} cambiados, {n_err} con error")
    msg = _f("Cambio de contraseñas de «{0}»: {1} cambiados, {2} sin cambiar.", job["cred"], len(ok_ids), len(rest))
    services.add_event("warning" if n_err else sev, "Cambio de contraseñas", msg + "\n" + result
                       + "".join(f"\n{r['name']}: {r['why']}" for r in job["rows"] if r["st"] in ("err", "reverted")),
                       notify=bool(n_err))


def close() -> None:
    global _job
    with _lock:
        if _job is not None and _job["ended"] is not None:
            _job = None


# ------------------------------------------------------------------ pantalla (Credenciales › Cambiar la contraseña)
from fastapi import APIRouter, Request  # noqa: E402
from fastapi.responses import JSONResponse, RedirectResponse  # noqa: E402

router = APIRouter()


def _allowed(user) -> bool:
    from . import perms
    return perms.has(user, "credentials") and perms.has(user, "push")


@router.get("/credentials/{cid}/rotate")
def rotate_page(request: Request, cid: int):
    from .auth import require
    from .web import render
    user = require(request, "admin")
    with SessionLocal() as db:
        cred = db.get(Credential, cid)
        if cred is None:
            return RedirectResponse("/credentials", status_code=303)
        name, username = cred.name, cred.username
    j = state()
    return render(request, "credrotate.html", user, cid=cid, cname=name, cuser=username, devs=devices_of(cid),
                  allowed=_allowed(user), job=j if j and j["cid"] == cid else None, busy=bool(j and not j["done"]))


@router.post("/credentials/{cid}/rotate")
async def rotate_start(request: Request, cid: int):
    from .auth import require
    from .web import flash, log_action
    user = require(request, "admin")
    back = f"/credentials/{cid}/rotate"
    if not _allowed(user):
        flash(request, _("Hace falta poder ver las credenciales y enviar configuraciones a los equipos."), "error")
        return RedirectResponse(back, status_code=303)
    form = await request.form()
    new, again = form.get("new_password") or "", form.get("new_password2") or ""
    why = problem(new, again)
    if why is None and form.get("accept_risk") != "on":
        why = _("Para usarlo hay que aceptar el aviso: la función no se probó con todos los equipos.")
    if why is None and form.get("confirm") != "on":
        why = _("Marque la casilla de confirmación.")
    if why:
        flash(request, why, "error")
        return RedirectResponse(back, status_code=303)
    ok, why = start(cid, new, user.username)
    if not ok:
        flash(request, why, "error")
    else:
        log_action(request, user, "cred_rotate_start", f"credencial {cid} (aviso aceptado: no probado en todos los equipos)")
    return RedirectResponse(back, status_code=303)


@router.post("/credentials/rotate/generate")
def rotate_generate(request: Request):
    from .auth import require
    require(request, "admin")
    return JSONResponse({"pw": generate()}, headers={"Cache-Control": "no-store"})


@router.get("/credentials/rotate/job")
def rotate_job(request: Request):
    from .auth import require
    from .i18n import tmsg
    require(request, "admin")
    j = state()
    if j:
        j["result"] = tmsg(j.get("result") or "")
        for r in j["rows"]:
            r["why"] = tmsg(r.get("why") or "")
    return JSONResponse({"job": j}, headers={"Cache-Control": "no-store"})


@router.post("/credentials/rotate/close")
def rotate_close(request: Request):
    from .auth import require
    require(request, "admin")
    j = state()
    close()
    return RedirectResponse(f"/credentials/{j['cid']}/rotate" if j else "/credentials", status_code=303)

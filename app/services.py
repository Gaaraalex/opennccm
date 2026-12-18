"""Lógica de negocio: respaldos, cambios, cumplimiento, reversión, alertas y CVE."""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import mimetypes
import re
import smtplib
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.message import EmailMessage

import requests
from jinja2.sandbox import SandboxedEnvironment
from sqlalchemy import delete, select, text as sql_text

from .config import NVD_API_KEY, WORKERS
from .crypto import decrypt, encrypt, try_decrypt
from .db import (ChangeRequest, ComplianceResult, ConfigVersion, Device, Event, Policy, SessionLocal,
                 Vulnerability, audit, get_setting, now)
from .drivers import FASTPATH, IOS, clean_config, compare_text, config_serial, get_profile, inventory_followup, parse_inventory, telnet_supported
from .drivers import HTTP_ONLY as _HTTP_ONLY
from .rollback import fastpath_style, rollback_plan
from .i18n import N_

log = logging.getLogger("opennccm")
pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="ncm")  # trabajo por equipo
jobs = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ncm-job")   # orquestación (usa `pool`)
_device_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()

SEV_ORDER = {"info": 0, "warning": 1, "minor": 1, "major": 2, "critical": 3}


def device_lock(device_id: int) -> threading.Lock:
    with _locks_guard:
        return _device_locks.setdefault(device_id, threading.Lock())


# --------------------------------------------------------------------------- conexión
# «Signature verification (ssh-rsa) failed»: el saludo SSH de un EdgeSwitch 16 150W (1.9.3) falla de vez en cuando
# al entrar (antes de enviar nada); al segundo intento entra bien
TRANSIENT_SSH = re.compile(r"(?i)no existing session|error reading ssh protocol banner|connection reset|"
                           r"forzado la interrupci|eoferror|socket is closed|signature verification \(\S+\) failed")


def _connect_retry(handler, params: dict, tries: int = 3):
    """Un fallo pasajero del SSH al entrar (el equipo está atendiendo otras sesiones: visto en un CHR con varios
    respaldos y solicitudes a la vez, «Paramiko: 'No existing session'») se reintenta dos veces. Una contraseña mala o
    un equipo que no responde no se reintentan."""
    for n in range(tries):
        try:
            return handler(**params)
        except Exception as e:  # noqa: BLE001
            if n == tries - 1 or not TRANSIENT_SSH.search(f"{type(e).__name__}: {e}"):
                raise
            log.info("%s: fallo pasajero al entrar por SSH (%s); reintento", params.get("host"), str(e)[:120])
            time.sleep(3 * (n + 1))


def _release_db(dev) -> None:
    """Antes de hablar con el equipo (segundos o minutos) se devuelve al grupo la conexión a la base que tenía tomada
    la sesión del equipo, si no tiene nada sin guardar; la vuelve a pedir sola cuando haga falta. Antes cada respaldo
    la retenía todo el tiempo del SSH: con 16 a la vez se agotaban las 15 de SQLite y los demás fallaban a los 30 s
    con «QueuePool limit of size 5 overflow 10 reached» (un falso error de SSH en equipos que estaban bien) y las
    páginas se quedaban esperando una conexión (pantalla en negro durante «Respaldar todos»)."""
    from sqlalchemy.orm import object_session
    from sqlalchemy.orm.exc import UnmappedInstanceError
    try:
        s = object_session(dev)
    except UnmappedInstanceError:  # un equipo armado a mano (imagen .fxi de WatchGuard, restaurar en otro): sin sesión
        return
    if s is not None and not (s.new or s.dirty or s.deleted) and s.in_transaction():
        try:
            s.commit()
        except Exception as e:  # noqa: BLE001 - nunca impide conectar
            log.info("No se pudo soltar la conexión a la base antes del SSH: %s", e)


def _fireware_logout(conn, command: str = "") -> None:
    """Fireware no cierra la sesión de administración al cortarse el SSH: queda abierta hasta que vence su tiempo de
    inactividad (se ve en «who»). Cada respaldo dejaba una más y una solicitud que fallaba dentro de «configure» dejaba
    el modo de edición tomado: el Firebox rechazaba la imagen .fxi y los cambios de cualquier otro administrador con
    «The Device Administrator admin from … has selected Edit Mode» (visto en un T40 con Fireware 12.8.1). Al cerrar se
    sale de «configure» y se cierra la sesión con «exit», como un administrador."""
    for _ in range(4):
        try:
            if not conn.check_config_mode():
                break
            conn.write_channel("exit" + conn.RETURN)
            time.sleep(0.5)
            conn.read_channel()
        except Exception:  # noqa: BLE001 - la sesión puede estar ya cortada
            return
    try:
        conn.write_channel("exit" + conn.RETURN)
        time.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass


DISABLED_MSG = N_("El equipo está desactivado: OpenNCCM no se comunica con él. Actívalo en Editar → «Habilitado» para usarlo.")


class DeviceDisabled(RuntimeError):
    """Un equipo desactivado queda aislado: OpenNCCM no abre ninguna conexión con él (SSH, Telnet, HTTP, SFTP ni FTP)."""

    def __init__(self):
        super().__init__(DISABLED_MSG)


def ensure_enabled(dev) -> None:
    """Corta antes de tocar el equipo físico si está desactivado (todas las conexiones pasan por aquí)."""
    if getattr(dev, "enabled", True) is False:
        raise DeviceDisabled()


def _connect_arubaos(dev, handler, params: dict, cred_name: str, secret: str, password: str):
    """ArubaOS (controladoras y Mobility Access Switch como el S2500) entra en «(nombre) >» y Netmiko pasa a «enable»
    al conectar. Si la contraseña de enable falta o no sirve, el equipo la vuelve a pedir y todo terminaba en
    «Pattern not detected: '\\(nombre\\)\\ '», sin decir qué faltaba. Sin enable en la credencial se prueba la de
    ingreso (muy habitual) y, si no sirve, se explica qué hacer."""
    from netmiko.exceptions import ReadTimeout
    try:
        conn = _connect_retry(handler, dict(secret=secret or password, **params))
    except (ReadTimeout, ValueError) as e:
        if secret:
            raise RuntimeError(f"El equipo no aceptó la contraseña de enable de la credencial «{cred_name}». "
                               "Corríjala en Credenciales → Enable / secret.") from e
        raise RuntimeError(
            "El equipo pide contraseña para el modo privilegiado (enable) y no aceptó la de ingreso. Escriba la "
            f"contraseña de enable en la credencial «{cred_name}» (Credenciales → Enable / secret).") from e
    if not secret:
        log.info("%s: enable aceptó la contraseña de ingreso (la credencial no tiene contraseña de enable)", dev.name)
    return conn


JUNOS_LOGIN_WAIT = 90  # segundos para que aparezca el prompt de Junos después de entrar


def junos_slow_login() -> None:
    """Junos: algunos equipos tardan en abrir la CLI después de entrar (muestran «--- JUNOS 21.4R3-S5.4 built …» un
    rato y después «{master:0}» y el prompt; visto en un switch con 21.4R3-S5.4). El driver de netmiko espera ese prompt
    solo 20 s y fallaba con «Pattern not detected: '[%>$#]'» aunque el usuario y la contraseña eran correctos. Aquí la
    espera inicial de Junos pasa a JUNOS_LOGIN_WAIT (el resto de las esperas no cambia)."""
    from netmiko.juniper.juniper import JuniperBase
    if getattr(JuniperBase._test_channel_read, "_ncm_slow", False):
        return
    original = JuniperBase._test_channel_read

    def _test_channel_read(self, count: int = 40, pattern: str = "") -> str:
        if pattern:
            return self.read_until_pattern(pattern=pattern, read_timeout=JUNOS_LOGIN_WAIT)
        return original(self, count=count, pattern=pattern)

    _test_channel_read._ncm_slow = True
    JuniperBase._test_channel_read = _test_channel_read


def connect(dev: Device):
    from netmiko import ConnectHandler

    from app import legacy_ssh

    ensure_enabled(dev)

    legacy_ssh.enable()  # equipos antiguos que solo ofrecen ssh-rsa / kex SHA-1 (p. ej. Ubiquiti EdgeSwitch)
    if dev.device_type.startswith("juniper"):
        junos_slow_login()

    prof = get_profile(dev.device_type)
    cred = dev.credential
    if cred is None:
        raise RuntimeError("El dispositivo no tiene credencial asignada")
    device_type = dev.device_type
    if dev.protocol == "telnet":
        if not telnet_supported(dev.device_type):
            raise RuntimeError(f"Telnet no soportado para {prof.label}; use SSH")
        device_type = f"{dev.device_type}_telnet"
    secret = decrypt(cred.secret_enc)
    password = decrypt(cred.password_enc)
    params = dict(device_type=device_type, host=dev.host, port=dev.port, username=cred.username,
                  password=password, conn_timeout=20, timeout=60, auth_timeout=30, banner_timeout=30,
                  fast_cli=False)
    _release_db(dev)
    if dev.device_type == "aruba_os":
        return _connect_arubaos(dev, ConnectHandler, params, cred.name, secret, password)
    try:
        conn = _connect_retry(ConnectHandler, dict(secret=secret, **params))
    except ValueError as e:
        # Algunos drivers (p. ej. Ubiquiti EdgeSwitch) entran a «enable» al conectar y fallan si el equipo
        # pide una contraseña que la credencial no tiene.
        if "enable mode" not in str(e):
            raise
        if secret:
            raise RuntimeError(f"El equipo no aceptó la contraseña de enable de la credencial «{cred.name}». "
                               "Corríjala en Credenciales → Enable / secret.") from e
        try:  # muchos equipos usan la misma contraseña para ingresar y para enable
            conn = ConnectHandler(secret=password, **params)
        except ValueError as e2:
            if "enable mode" not in str(e2):
                raise
            raise RuntimeError(
                "El equipo pide contraseña para el modo privilegiado (enable) y no se pudo entrar ni sin "
                f"contraseña ni con la de ingreso. Escriba la contraseña de enable en la credencial «{cred.name}» "
                "(Credenciales → Enable / secret).") from e2
        log.info("%s: enable aceptó la contraseña de ingreso (la credencial no tiene contraseña de enable)",
                 dev.name)
    if dev.device_type == "watchguard_fireware":
        conn.cleanup = types.MethodType(_fireware_logout, conn)
    if prof.family not in (IOS, FASTPATH):  # Juniper, Huawei, MikroTik, Linux...: no tienen modo «enable»
        return conn
    try:
        privileged = conn.check_enable_mode()
    except Exception:  # noqa: BLE001 - driver sin modo enable
        privileged = True
    if privileged:
        return conn
    # Ingresó en modo usuario («>»): sin modo privilegiado no se puede leer la configuración.
    # Con la credencial sin enable se prueba la contraseña de ingreso (muy habitual).
    conn.secret = secret or password
    try:
        conn.enable()
        privileged = conn.check_enable_mode()
    except Exception:  # noqa: BLE001
        privileged = False
    if not privileged:
        conn.disconnect()
        if secret:
            raise RuntimeError(f"El equipo no aceptó la contraseña de enable de la credencial «{cred.name}». "
                               "Corríjala en Credenciales → Enable / secret.")
        raise RuntimeError(
            "El equipo entró en modo usuario («>») y pide contraseña para el modo privilegiado (enable); no se pudo "
            f"entrar con la contraseña de ingreso. Escriba la contraseña de enable en la credencial «{cred.name}» "
            "(Credenciales → Enable / secret).")
    if not secret:
        log.info("%s: enable aceptó la contraseña de ingreso (la credencial no tiene contraseña de enable)", dev.name)
    return conn


# --------------------------------------------------------------------------- eventos y alertas
# Categorías de eventos: se guardan en español en la base de datos y se traducen al mostrarlas
EVENT_CATEGORIES = [
    N_("Actualización de firmware"), N_("Cambio de configuración"), N_("Conflicto arranque/ejecución"),
    N_("Copia de recuperación"), N_("Copia de recuperación fallida"), N_("Cuenta bloqueada"),
    N_("Desviación de línea base"), N_("Infracción de cumplimiento"), N_("Informe programado no enviado"),
    N_("Respaldo fallido"), N_("Respaldo programado"), N_("Reversión automática"), N_("Reversión automática fallida"),
    N_("Solicitud de cambio ejecutada"), N_("Solicitud de cambio pendiente"), N_("Syslog de cambio"),
    N_("Vulnerabilidad de firmware"), N_("Imagen .fxi sin crear"), N_("Respaldo al volver a responder"),
    N_("Archivos .backup/.rsc sin crear"), N_("Copias protegidas (firmware)"),
    N_("Equipo reemplazado"), N_("Tarjeta de control cambiada"), N_("Reversión automática en pausa"),
    N_("Tarea programada sin aplicar"), N_("Alta desde el mapa"), N_("Salud del equipo"), N_("Cambio de contraseñas"),
]


def add_event(severity: str, category: str, message: str, device_id: int | None = None, notify=True):
    with SessionLocal() as db:
        db.add(Event(severity=severity, category=category, message=message, device_id=device_id))
        db.commit()
    if notify:
        minimum = get_setting("alert_min_severity", "warning")
        if SEV_ORDER.get(severity, 0) >= SEV_ORDER.get(minimum, 1):
            pool.submit(send_alert, f"[OpenNCCM][{severity.upper()}] {category}", message)


def send_mail(to: list[str], subject: str, body: str, attachments: list[tuple[str, bytes]] | None = None) -> str | None:
    """Correo por el SMTP de Ajustes; devuelve el error (o None). Sin servidor configurado no hace nada."""
    host = get_setting("smtp_host")
    if not (to and host):
        return None
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = get_setting("smtp_from", "opennccm@localhost")
        msg["To"] = ", ".join(to)
        msg.set_content(body)
        for name, data in attachments or []:  # el tipo sale del nombre (.csv de las alarmas, .pdf/.docx de los informes Pro)
            ctype = "text/csv" if name.lower().endswith(".csv") else mimetypes.guess_type(name)[0] or "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        port = int(get_setting("smtp_port", "587") or 587)
        security = get_setting("smtp_security", "starttls")
        cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
        with cls(host, port, timeout=20) as s:
            if security == "starttls":
                s.starttls()
            user = get_setting("smtp_user")
            if user:
                s.login(user, get_setting("smtp_password"))
            s.send_message(msg)
    except Exception as e:  # noqa: BLE001
        log.warning("Fallo al enviar correo: %s", e)
        return f"SMTP: {e}"
    return None


def send_alert(subject: str, body: str, attachments: list[tuple[str, bytes]] | None = None,
               email_only: bool = False) -> list[str]:
    errors = []
    to = [a.strip() for a in get_setting("alert_emails").split(",") if a.strip()]
    host = get_setting("smtp_host")
    if email_only and not (to and host):
        return ["Configure el servidor SMTP y los destinatarios en Ajustes"]
    if to and host:
        err = send_mail(to, subject, body, attachments)
        if err:
            errors.append(err)
    if email_only:
        return errors
    hook = get_setting("webhook_url")
    if hook:
        try:
            # Compatible con Slack, Mattermost, Rocket.Chat, Google Chat y Teams (incoming webhook)
            requests.post(hook, json={"text": f"*{subject}*\n{body}"}, timeout=15)
        except Exception as e:  # noqa: BLE001
            errors.append(f"Webhook: {e}")
    tg_token, tg_chat = get_setting("telegram_token"), get_setting("telegram_chat_id")
    if tg_token and tg_chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tg_token}/sendMessage",
                          json={"chat_id": tg_chat, "text": f"{subject}\n{body}"[:4000]}, timeout=15)
        except Exception as e:  # noqa: BLE001
            errors.append(f"Telegram: {e}")
    return errors


# --------------------------------------------------------------------------- diffs
def diff_lines(a: str, b: str, a_name="anterior", b_name="actual", context=3) -> list[str]:
    return list(difflib.unified_diff(a.splitlines(), b.splitlines(), a_name, b_name, lineterm="",
                                     n=context))


EXACT_DIFF_MAX = 3000  # líneas del tramo distinto hasta las que se compara sin atajos (autojunk=False)


def _opcodes(la: list[str], lb: list[str]) -> list[tuple]:
    """Como SequenceMatcher.get_opcodes(), pero rápido con configuraciones enormes (el XML de un WatchGuard pasa de
    40.000 líneas, muchas repetidas): el principio y el final iguales se apartan antes de comparar, y si lo que queda
    sigue siendo muy largo se usa autojunk (sin él, 40.000 líneas tardaban 26 s). Las configuraciones normales se
    comparan exactamente como siempre."""
    if max(len(la), len(lb)) <= EXACT_DIFF_MAX:
        return difflib.SequenceMatcher(None, la, lb, autojunk=False).get_opcodes()
    pre = 0
    while pre < len(la) and pre < len(lb) and la[pre] == lb[pre]:
        pre += 1
    suf = 0
    while suf < len(la) - pre and suf < len(lb) - pre and la[-1 - suf] == lb[-1 - suf]:
        suf += 1
    ma, mb = la[pre:len(la) - suf], lb[pre:len(lb) - suf]
    out = [("equal", 0, pre, 0, pre)] if pre else []
    if ma or mb:
        for tag, i1, i2, j1, j2 in _anchored(ma, mb, 0, 0, 0):
            if tag == "equal" and out and out[-1][0] == "equal":
                t = out.pop()
                out.append(("equal", t[1], pre + i2, t[3], pre + j2))
            else:
                out.append((tag, pre + i1, pre + i2, pre + j1, pre + j2))
    if suf:
        if out and out[-1][0] == "equal":
            t = out.pop()
            out.append(("equal", t[1], len(la), t[3], len(lb)))
        else:
            out.append(("equal", len(la) - suf, len(la), len(lb) - suf, len(lb)))
    return out


def _anchored(a: list[str], b: list[str], oa: int, ob: int, depth: int) -> list[tuple]:
    """Tramo distinto muy largo (OLT ZTE C300: 40.000 líneas con cambios repartidos por todas las ONU; SequenceMatcher
    tardaba 6 s y ndiff 13 s): las líneas que salen una sola vez a cada lado y en el mismo orden se toman como fijas
    («patience diff») y solo se comparan los huecos entre ellas, que son cortos. oa/ob: desplazamiento del tramo."""
    if max(len(a), len(b)) <= EXACT_DIFF_MAX or depth > 4:
        return [(t, oa + i1, oa + i2, ob + j1, ob + j2) for t, i1, i2, j1, j2 in
                difflib.SequenceMatcher(None, a, b, autojunk=max(len(a), len(b)) > EXACT_DIFF_MAX).get_opcodes()]
    from collections import Counter
    from bisect import bisect_left
    ca, cb = Counter(a), Counter(b)
    jb = {ln: j for j, ln in enumerate(b) if cb[ln] == 1}
    pairs = [(i, jb[ln]) for i, ln in enumerate(a) if ca[ln] == 1 and ln in jb]
    # la subsecuencia creciente más larga de las posiciones en b: las fijas que respetan el orden de los dos lados
    tails, idx, back = [], [], [-1] * len(pairs)
    for k, (_i, j) in enumerate(pairs):
        p = bisect_left(tails, j)
        if p == len(tails):
            tails.append(j); idx.append(k)
        else:
            tails[p] = j; idx[p] = k
        back[k] = idx[p - 1] if p else -1
    if not idx:
        return [(t, oa + i1, oa + i2, ob + j1, ob + j2) for t, i1, i2, j1, j2 in
                difflib.SequenceMatcher(None, a, b, autojunk=True).get_opcodes()]
    anchors, k = [], idx[-1]
    while k >= 0:
        anchors.append(pairs[k]); k = back[k]
    anchors.reverse()
    out: list[tuple] = []

    def add(op):
        if op[0] == "equal" and out and out[-1][0] == "equal" and out[-1][2] == op[1] and out[-1][4] == op[3]:
            t = out.pop()
            op = ("equal", t[1], op[2], t[3], op[4])
        if op[1] < op[2] or op[3] < op[4]:
            out.append(op)

    pi = pj = 0
    for i, j in anchors + [(len(a), len(b))]:
        if pi < i or pj < j:
            ga, gb = a[pi:i], b[pj:j]
            if not ga:
                add(("insert", oa + pi, oa + pi, ob + pj, ob + j))
            elif not gb:
                add(("delete", oa + pi, oa + i, ob + pj, ob + pj))
            else:
                for op in _anchored(ga, gb, oa + pi, ob + pj, depth + 1):
                    add(op)
        if i < len(a):
            add(("equal", oa + i, oa + i + 1, ob + j, ob + j + 1))
        pi, pj = i + 1, j + 1
    return out


DIFF_ROWS_MAX = 2000  # filas de la comparación que se dibujan en la página; el resto, en la descarga .diff


def cap_rows(rows: list) -> tuple[list, int]:
    """(filas a dibujar, total si se cortó o 0). Una configuración de 40.000 líneas nueva entera dejaba la página
    con 40.000 filas: lenta de cargar y de mover."""
    return (rows[:DIFF_ROWS_MAX], len(rows)) if len(rows) > DIFF_ROWS_MAX else (rows, 0)


def side_by_side(a: str, b: str, context: int = 3) -> list[tuple]:
    """Filas (tipo, nº izq, texto izq, nº der, texto der). tipo: e=igual c=cambio d=borrado a=agregado s=salto."""
    la, lb = a.splitlines(), b.splitlines()
    rows: list[tuple] = []
    for tag, i1, i2, j1, j2 in _opcodes(la, lb):
        if tag == "equal":
            n = i2 - i1
            if n > 2 * context:
                for k in range(context):
                    rows.append(("e", i1 + k + 1, la[i1 + k], j1 + k + 1, lb[j1 + k]))
                rows.append(("s", None, f"… {n - 2 * context} líneas iguales …", None, ""))
                for k in range(n - context, n):
                    rows.append(("e", i1 + k + 1, la[i1 + k], j1 + k + 1, lb[j1 + k]))
            else:
                for k in range(n):
                    rows.append(("e", i1 + k + 1, la[i1 + k], j1 + k + 1, lb[j1 + k]))
        else:
            n = max(i2 - i1, j2 - j1)
            for k in range(n):
                left = i1 + k < i2
                right = j1 + k < j2
                kind = "c" if left and right else ("d" if left else "a")
                rows.append((kind, i1 + k + 1 if left else None, la[i1 + k] if left else "",
                             j1 + k + 1 if right else None, lb[j1 + k] if right else ""))
    return _trim_edges(rows, context)  # recorta los bloques iguales del inicio y del final


def _trim_edges(rows: list[tuple], context: int) -> list[tuple]:
    changed = [i for i, r in enumerate(rows) if r[0] in "cda"]
    if not changed:
        return []
    start, end = max(0, changed[0] - context), min(len(rows), changed[-1] + context + 1)
    out = rows[start:end]
    if start > 0:
        out.insert(0, ("s", None, f"… {start} líneas …", None, ""))
    if end < len(rows):
        out.append(("s", None, f"… {len(rows) - end} líneas …", None, ""))
    return out


def diff_stats(a: str, b: str) -> tuple[int, int]:
    """(líneas agregadas, quitadas). Con las mismas operaciones que la comparación lado a lado: ndiff tardaba 13 s en
    una OLT ZTE C300 de 40.000 líneas."""
    added = removed = 0
    for tag, i1, i2, j1, j2 in _opcodes(a.splitlines(), b.splitlines()):
        if tag != "equal":
            removed += i2 - i1
            added += j2 - j1
    return added, removed


def latest_version(db, device_id: int, kind="running") -> ConfigVersion | None:
    return db.scalars(select(ConfigVersion).where(ConfigVersion.device_id == device_id,
                                                  ConfigVersion.kind == kind)
                      .order_by(ConfigVersion.id.desc()).limit(1)).first()


def latest_versions(db, device_ids=None, kind="running") -> dict[int, ConfigVersion]:
    """La última versión de muchos equipos en una sola consulta ({equipo: versión}); «device_ids» None: de todos.
    Para las páginas que recorren todos los equipos (búsqueda, IPAM): una consulta por equipo era lo lento."""
    from sqlalchemy import func
    last = select(func.max(ConfigVersion.id)).where(ConfigVersion.kind == kind).group_by(ConfigVersion.device_id)
    if device_ids is not None:
        ids = list(device_ids)
        if not ids:
            return {}
        last = last.where(ConfigVersion.device_id.in_(ids))
    return {v.device_id: v for v in db.scalars(select(ConfigVersion).where(ConfigVersion.id.in_(last.scalar_subquery())))}


# última línea con la que siempre termina «show running-config» en estas plataformas
END_MARK = {"cisco_ios": "end", "cisco_xe": "end", "arista_eos": "end", "cisco_asa": ": end"}


def _normalize_for_compare(text: str) -> list[str]:
    return [l.rstrip() for l in compare_text(text).splitlines()
            if l.strip() and not re.match(r"^\s*(!|#|Building|Current configuration|Using \d+ out of)", l)]


def same_config(prev_text: str, new_clean: str, prof) -> bool:
    """¿La versión guardada es igual a la nueva si se limpia con las reglas actuales? Las versiones guardadas antes de
    ampliar las líneas que se ignoran (fechas, horas, tiempo encendido) aún las contienen: sin esto, el primer respaldo
    tras actualizar OpenNCCM las vería como un cambio."""
    return compare_text(clean_config(prev_text, prof)) == compare_text(new_clean)


def versions_differ(a, b, prof) -> bool:
    """¿Dos versiones guardadas son distintas? Como same_config: una línea base guardada antes de ampliar las líneas
    volátiles (p. ej. «! System Up Time» de Ubiquiti) no debe dejar el equipo «distinto de la base» para siempre."""
    return a.sha256 != b.sha256 and not same_config(decrypt(a.content_enc),
                                                    clean_config(decrypt(b.content_enc), prof), prof)


# --------------------------------------------------------------------------- respaldo
FW_CHANGED: set[int] = set()  # equipos cuyo último respaldo trajo otra versión de firmware (lo usa app/fullcopy.py)
REPLACED: set[int] = set()  # otro aparato en la ficha en el respaldo en curso (app/units.py)


def backup_device(device_id: int, trigger="manual", username: str | None = None) -> str:
    with SessionLocal() as db:  # desactivado: no se toca el equipo ni se cuenta como fallo
        d = db.get(Device, device_id)
        if d is not None and not d.enabled:
            log.info("Respaldo del equipo %s [%s]: desactivado, no se conecta", device_id, trigger)
            if trigger == "push":
                end_maintenance(device_id)
            return "disabled"
    from . import prohooks  # equipo de una sede con recolector (módulo Pro): lo respalda el recolector
    if prohooks.remote_backup is not None:
        try:
            queued = prohooks.remote_backup(device_id, trigger, username)
        except Exception as e:  # noqa: BLE001  (si el módulo falla, se respalda desde aquí como siempre)
            log.warning("Recolector: no se pudo pasar el respaldo de %s: %s", device_id, e)
            queued = None
        if queued:
            if trigger == "push":
                end_maintenance(device_id)
            return queued
    lock = device_lock(device_id)
    if not lock.acquire(timeout=300):
        log.warning("Respaldo del equipo %s [%s]: ocupado, se omite", device_id, trigger)
        if trigger == "push":
            end_maintenance(device_id)  # no dejar la ventana de mantenimiento abierta
        return "busy"
    result = "error"
    try:
        result = _backup_device(device_id, trigger, username, report=False)
        if result == "error":
            result = _check_and_retry(device_id, trigger, username)
        log.info("Respaldo del equipo %s [%s]: %s", device_id, trigger, result)
        return result
    finally:
        if trigger == "push":
            end_maintenance(device_id)
        lock.release()
        fw_changed = device_id in FW_CHANGED
        replaced = device_id in REPLACED
        if result in ("first", "changed", "unchanged"):  # si no salió se conservan para el respaldo que sí salga
            FW_CHANGED.discard(device_id)
            REPLACED.discard(device_id)
        from . import fullcopy  # copias completas «al cambiar» (.fxi de WatchGuard, .backup/.rsc de MikroTik)
        fullcopy.after_backup(device_id, result, fw_changed, replaced)


# Respaldo fallido: antes de dar la alarma se comprueba qué pasó y, si tiene arreglo, se reintenta solo.
#   «interno»: la falla fue de OpenNCCM (base ocupada, sin conexiones libres): se reintenta.
#   «red»: el equipo tardó o cortó la sesión (tiempo agotado, «No existing session», prompt que no llegó): si su puerto
#          SSH responde se reintenta; si no responde, es que está caído o inalcanzable y no tiene sentido.
#   El resto (contraseña rechazada, clave SSH cambiada, sin credencial, comando no reconocido) necesita a una persona.
RETRY_INTERNAL = re.compile(r"(?i)QueuePool limit|database is locked|OperationalError|disk I/O error|"
                            r"El equipo está ocupado")
RETRY_NETWORK = re.compile(r"(?i)timed? ?out|timeout|TCP connection to device failed|No existing session|Error reading SSH protocol banner|"
                           r"Connection reset|forzado la interrupci|EOFError|Socket is closed|Pattern not detected|"
                           r"incompleta|vacía o inválida|SSH session not active")
RETRY_WAITS = (8, 25)  # segundos antes del 2.º y del 3.er intento


def _port_open(host: str, port: int, timeout: float = 6) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_and_retry(device_id: int, trigger: str, username: str | None) -> str:
    """Comprobación después de un respaldo fallido: por qué falló y, si se puede, otro intento. Antes de esto un equipo
    en línea quedaba con error (p. ej. «QueuePool limit … reached») hasta que alguien le daba a «Respaldar» a mano."""
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        if dev is None:
            return "missing"
        name, host, port, err, dtype = dev.name, dev.host, dev.port or 22, dev.last_error or "", dev.device_type
    kind = "interno" if RETRY_INTERNAL.search(err) else "red" if RETRY_NETWORK.search(err) else None
    first = err.strip().splitlines()[0][:200] if err.strip() else "sin detalle"
    steps = [f"1.er intento: {first}"]
    result = "error"
    if kind == "red" and get_profile(dtype).key not in HTTP_ONLY and not _port_open(host, port):
        steps.append(f"Comprobación: el equipo no responde en {host}:{port}; no se reintenta ahora. Cada hora se "
                     "mira si vuelve a responder y entonces se respalda solo.")
        kind = None
    if kind:
        steps.append("Comprobación: la falla fue de OpenNCCM (base de datos ocupada); se reintenta." if kind == "interno"
                     else f"Comprobación: el puerto {port} responde; se reintenta.")
        for n, wait in enumerate(RETRY_WAITS, start=2):
            time.sleep(wait)
            result = _backup_device(device_id, trigger, username, report=n == len(RETRY_WAITS) + 1)
            if result != "error":
                steps.append(f"{n}.º intento: correcto.")
                break
            with SessionLocal() as db:
                again = (db.get(Device, device_id).last_error or "").strip().splitlines()[:1]
            steps.append(f"{n}.º intento: " + (again[0][:200] if again else "sin detalle"))
        if result == "error" and kind == "red" and OFFLINE.search(err):
            steps.append("Cada hora se vuelve a intentar solo, hasta que se respalde.")
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        if result == "error":
            if len(steps) > 1:  # lo que se comprobó, debajo del error
                dev.last_error = ((dev.last_error or "") + "\n\n" + "\n".join(steps))[:2000]
                db.commit()
            # sin reintentos (contraseña rechazada, sin permiso, …): la alarma de siempre, con lo que se comprobó. Antes,
            # sin nada comprobado, caía en «Respaldo reintentado … se reintentó solo» (info) y no había alarma
            if not kind:
                add_event("major", "Respaldo fallido", f"{name} ({host}): {err}\n" + "\n".join(steps[1:]), device_id)
        else:
            add_event("info", "Respaldo reintentado", f"{name}: falló al primer intento y se reintentó solo." + "\n"
                      + "\n".join(steps), device_id)
    return result


# Equipos fuera de línea: un respaldo que falló porque el equipo no respondía (apagado, sin enlace, cortado) se reintenta
# solo. Cada hora se mira si esos equipos responden (ping o su puerto SSH: hay redes que filtran el ping) y, a medida que
# van volviendo, se respaldan. Los errores que necesitan a una persona (contraseña rechazada, clave SSH cambiada, …) no
# entran; tampoco los equipos de una sede con recolector, que no se ven desde aquí (los respalda su recolector).
# También entra el equipo que acepta la conexión y la corta enseguida («[Errno 104] Connection reset by peer»; en
# Windows 10054, «forzado la interrupción»): visto en una OLT ZTE C300 por telnet, con el puerto 23 respondiendo, que
# cortaba los tres intentos y se quedaba sin respaldo hasta que alguien le daba a «Respaldar» (suele ser el tope de
# sesiones telnet del equipo, que se libera solo).
OFFLINE = re.compile(r"(?i)timed? ?out|timeout|TCP connection to device failed|Connection refused|No route to host|"
                     r"Network is unreachable|Host is unreachable|Unable to connect|Errno 1(10|11|13)|Errno 10060|"
                     r"Errno 10061|No existing session|Error reading SSH protocol banner|no responde en|"
                     r"Connection reset|Errno 104\b|Errno 10054|forzado la interrupci")


def _ping(host: str) -> bool:
    import subprocess

    from . import nettools
    args, _limit = nettools.ping_args({"target": host, "count": 2, "timeout": 2, "ipv": ""})
    try:
        r = subprocess.run(args, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    # Windows devuelve 0 también con «Host de destino inaccesible»: ahí solo cuenta una respuesta con TTL
    return r.returncode == 0 and (not nettools.win() or b"TTL=" in r.stdout.upper())


def responds(host: str, port: int) -> bool:
    return _ping(host) or _port_open(host, port, 4)


def offline_devices() -> list[tuple[int, str, str, int]]:
    """Equipos con el último respaldo fallido porque no respondían: (id, nombre, host, puerto)."""
    with SessionLocal() as db:
        return [(d.id, d.name, d.host, d.port or 22) for d in db.scalars(select(Device).where(
            Device.retired_at.is_(None), Device.enabled.is_(True), Device.last_status == "error",
            Device.recolector_id.is_(None)))
            if OFFLINE.search(d.last_error or "") and not (d.maintenance_until and d.maintenance_until > now())]


def retry_offline() -> dict:
    """Tarea de cada hora: respalda los equipos fuera de línea que ya responden. Devuelve {"offline", "back", "ok"}."""
    rows = offline_devices()
    if not rows:
        return {"offline": 0, "back": 0, "ok": 0}
    with ThreadPoolExecutor(min(16, len(rows))) as ex:
        back = [r for r, alive in zip(rows, ex.map(lambda r: responds(r[2], r[3]), rows)) if alive]
    log.info("Equipos fuera de línea: %d, ya responden %d", len(rows), len(back))
    results = list(pool.map(lambda r: backup_device(r[0], "scheduled", "scheduler"), back))
    ok = 0
    for (dev_id, name, host, _port), res in zip(back, results):
        if res not in ("error", "busy", "missing", "disabled"):
            ok += 1
            add_event("info", "Respaldo al volver a responder",
                      f"{name} ({host}) no respondía en el respaldo anterior; volvió a responder y se respaldó.", dev_id,
                      notify=False)
    return {"offline": len(rows), "back": len(back), "ok": ok}


def mikrotik_backup_file(device_id: int, password: str = "") -> tuple[str, bytes]:
    """RouterOS: crea un .backup en el equipo («/system backup save»), lo trae por SFTP y lo borra del equipo. El .backup
    es binario y solo se restaura en el mismo modelo; sin contraseña va sin cifrar («dont-encrypt=yes»). Antes de crear
    nada se comprueban los permisos de la cuenta, y se espera a que el equipo termine de escribirlo (app/mtfiles.py)."""
    import paramiko

    from . import mtfiles
    if password and not re.fullmatch(r"[\w.,:;!?@#%&*+=/-]{1,64}", password):
        raise ValueError("La contraseña del .backup solo admite letras, números y . , : ; ! ? @ # % & * + = / - (hasta 64)")
    lock = device_lock(device_id)
    if not lock.acquire(timeout=60):
        raise RuntimeError("El equipo está ocupado con otra tarea")
    try:
        with SessionLocal() as db:
            dev = db.get(Device, device_id)
            if dev is None or dev.device_type != "mikrotik_routeros":
                raise RuntimeError("Solo los equipos MikroTik RouterOS hacen archivos .backup")
            username = dev.credential.username if dev.credential else ""
            conn = connect(dev)
        try:
            perm = mtfiles.read_perms(conn, username)
            if perm["level"] != "full":
                raise mtfiles.PermError(perm) if perm["level"] in ("none", "unknown") else RuntimeError(
                    f"La credencial no puede crear el .backup (grupo «{perm['group']}», le falta "
                    f"{', '.join(perm['missing_backup'])}): no se creó nada en el equipo")
            sftp = paramiko.SFTPClient.from_transport(conn.remote_conn.get_transport())
            try:
                got = mtfiles.make_files(conn, sftp, backup=True, rsc=False, key=password, sensitive=True, v7=False,
                                         stamp=time.strftime("%Y%m%d-%H%M%S"))
            finally:
                sftp.close()
        finally:
            conn.disconnect()
        return f"opennccm-{time.strftime('%Y%m%d-%H%M%S')}.backup", got["backup"]["data"]
    finally:
        lock.release()


def refresh_inventory_from_raw() -> int:
    """Relee la última salida de inventario guardada con el lector actual.

    Se ejecuta al iniciar: tras una actualización que mejora el lector, el modelo, la serie y el firmware se
    corrigen sin esperar al próximo respaldo. Devuelve cuántos equipos cambiaron."""
    changed = 0
    with SessionLocal() as db:
        for dev in db.scalars(select(Device).where(Device.inventory_raw_enc.is_not(None))):
            try:
                inv = parse_inventory(decrypt(dev.inventory_raw_enc), get_profile(dev.device_type))
            except Exception:  # noqa: BLE001 - un inventario ilegible no debe impedir el arranque
                continue
            new = {}
            for field, key in (("os_version", "os_version"), ("model", "model"), ("serial", "serial")):
                old = getattr(dev, field)
                if old and not re.search(r"[A-Za-z0-9]", old):  # valores basura previos («.......»)
                    old = None
                new[field] = inv[key] or old
            from . import units
            if units.key(dev.serial) and not units.key(new["serial"]):
                new["serial"] = dev.serial  # un valor de relleno no borra la serie buena
            if any(getattr(dev, f) != v for f, v in new.items()):
                units.rename(db, dev.id, dev.serial, new["serial"])  # el lector corregido: es el mismo aparato
                for f, v in new.items():
                    setattr(dev, f, v)
                changed += 1
        db.commit()
    return changed


def end_maintenance(device_id: int):
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        if dev and dev.maintenance_until:
            dev.maintenance_until = None
            db.commit()


def _read_neighbors(conn, device_type: str) -> str | None:
    """Vecinos LLDP/CDP para el mapa de la red (se puede desactivar en Ajustes). Nunca hace fallar el respaldo."""
    from . import topology
    cmds = topology.commands(device_type)
    if not cmds or get_setting("topology_enabled", "1") != "1":
        return None
    out = []
    ros = device_type == "mikrotik_routeros"
    if ros and get_setting("topology_romon", "0") == "1":
        cmds = list(cmds) + [topology.ROMON]  # los MikroTik alcanzables por RoMON (unos segundos más)
    for c in cmds:
        try:
            text = _ros_read(conn, c) if ros else conn.send_command(c, read_timeout=30)
            if c == topology.ROMON and re.search(r"expected end of command|bad command name|syntax error", text[:400]):
                c, text = topology.ROMON_PLAIN, _ros_read(conn, topology.ROMON_PLAIN)  # versión sin «proplist»
            out.append(topology.MARK + c + "\n" + text)
        except Exception as e:  # noqa: BLE001 - sin LLDP/CDP o la orden no existe: sin vecinos
            log.info("vecinos (%s): %s", c, e)
    return "\n".join(out)


def _ros_read(conn, cmd: str) -> str:
    """RouterOS muestra los caracteres no ASCII como su byte resaltado («Caba» F1 «as»). netmiko quita los códigos de la
    terminal y quedaría «CabaF1as»: se leen con los códigos, se marcan los bytes resaltados y después se quitan."""
    keep = getattr(conn, "ansi_escape_codes", False)
    conn.ansi_escape_codes = False
    try:
        if cmd.startswith("/tool romon"):
            # la búsqueda redibuja la tabla cada segundo y en RouterOS 6 se queda en «-- [Q quit…]» al terminar: se lee
            # hasta que deja de llegar salida (más que lo que dura la búsqueda) y, si no volvió el indicador, se envía «q»
            raw = conn.send_command_timing(cmd, last_read=12, read_timeout=60, strip_prompt=False)
            tail = conn.strip_ansi_escape_codes(raw)[-300:]
            if not re.search(r"\]\s*>\s*$", tail):
                conn.write_channel("q")
                try:
                    raw += conn.read_until_prompt(read_timeout=15)
                except Exception as e:  # noqa: BLE001
                    log.info("RoMON: no volvió el indicador: %s", e)
        else:
            raw = conn.send_command(cmd, read_timeout=60)
    finally:
        conn.ansi_escape_codes = keep
    from . import topology
    # netmiko no quita todos los códigos de color («ESC[34;1m»): lo que quede se borra aquí
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", conn.strip_ansi_escape_codes(topology.mark_hex(raw)))


def device_error(text: str) -> bool:
    """La salida es un error del equipo y no una configuración. Se miran las primeras líneas, no solo la primera:
    Fireware (WatchGuard) responde «^» en una línea y «% Invalid input detected at '^' marker.» en la siguiente."""
    head = "\n".join([ln for ln in text.splitlines() if ln.strip()][:5])
    return bool(re.search(r"(?im)^\s*(% ?Invalid|% ?Unrecognized|% ?Incomplete command|Unknown command|syntax error)",
                          head))


def access_denied(text: str) -> str:
    """Junos sin permiso para ver la configuración: si la clase de login del usuario no tiene «view-configuration»,
    «show configuration» responde solo los nombres de las secciones con «/* ACCESS-DENIED */» (visto en un QFX5100
    13.2X51-D25.3). Esa respuesta no es una copia: guardarla dejaba una versión que no se puede restaurar.
    Devuelve el motivo para el usuario, o "" si la salida es normal."""
    if not re.search(r"/\*\s*ACCESS-DENIED\s*\*/", text):
        return ""
    return ("El usuario de la credencial no tiene permiso para ver la configuración (el equipo respondió «ACCESS-DENIED»); "
            "no se guardó esta versión. En Junos, dele a su clase de login los permisos «view-configuration» y «secret»: "
            "set system login class <clase> permissions [ view view-configuration secret ]")


def replaced_serial(old: str | None, new: str | None) -> bool:
    """¿Es otro aparato? Las dos series se leyeron y no coinciden (sin contar mayúsculas ni espacios)."""
    from . import units
    return units.differ(old, new)


def _read_license(conn, prof) -> str | None:
    """Licencia del equipo (Profile.license_cmd), si se puede leer; un fallo aquí no estropea el respaldo."""
    if not prof.license_cmd:
        return None
    try:
        out = clean_config(conn.send_command(prof.license_cmd, read_timeout=60), prof).strip()
        if prof.license_ids and len(out) >= 10 and not device_error(out):  # el resumen solo trae los ID: el detalle
            ids = list(dict.fromkeys(re.findall(prof.license_ids, out)))[:5]
            parts = [clean_config(conn.send_command(f"{prof.license_cmd} {i}", read_timeout=60), prof).strip()
                     for i in ids]
            out = "\n\n".join(p for p in parts if len(p) >= 10 and not device_error(p))
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo leer la licencia (%s): %s", prof.license_cmd, e)
        return None
    return out if len(out) >= 10 and not device_error(out) else None


_LICENSE_TRIED: dict[int, tuple[float, float, str]] = {}  # último intento sin éxito, por equipo: (cuándo, espera, motivo)
LICENSE_RETRY = 24 * 3600  # la Web UI rechazó el ingreso: no insistir con la contraseña más de una vez al día
LICENSE_RETRY_NET = 3600  # no se llegó a la Web UI (no se envió la contraseña): se reintenta antes
_LICENSE_CHECKED: dict[int, float] = {}  # última relectura de una licencia completa que vence pronto, por equipo


def _license_missing(dev, prof) -> bool:
    """Falta leer la licencia: no hay ninguna guardada, o la guardada no está completa (Profile.license_mark). Si ya se
    intentó completarla y no se pudo, se reintenta pasada la espera: un día si la Web UI de Fireware rechazó el ingreso,
    una hora si no respondió. Una completa se vuelve a leer una vez al día si algo vence en 60 días o ya venció, para
    ver la renovación (app.licenses)."""
    if not dev.license_enc:
        return True
    saved = try_decrypt(dev.license_enc) or ""
    if not prof.license_mark or re.search(prof.license_mark, saved):
        from . import licenses
        if not licenses.due_soon(saved) or time.time() - _LICENSE_CHECKED.get(dev.id, 0) < LICENSE_RETRY:
            return False
        _LICENSE_CHECKED[dev.id] = time.time()
        return True
    tried, wait, _why = _LICENSE_TRIED.get(dev.id, (0, 0, ""))
    return time.time() - tried >= wait


def _fireware_license(dev, detail: str | None, other_unit: bool = False) -> tuple[str | None, str | None]:
    """WatchGuard: la feature key como se pega para restaurarla, con la firma de la Web UI (app.fireware_web), y el
    aviso si no se pudo (solo la primera vez que falla por ese motivo, para no repetirlo en cada reintento). Sin firma
    devuelve el detalle de la CLI, para no perder lo que sí se leyó, y se reintenta más tarde."""
    from . import fireware_web
    detail = detail or (try_decrypt(dev.license_enc) if dev.license_enc and not other_unit else None)
    if not detail or not fireware_web.parse_detail(detail):
        return detail, None
    try:
        if dev.credential is None:
            raise fireware_web.FirewareWebError("el equipo no tiene credencial")
        pw = decrypt(dev.credential.password_enc) if dev.credential.password_enc else ""
        text = fireware_web.build(detail, fireware_web.read_summary(dev, dev.credential.username, pw))
        if text is None:
            raise fireware_web.FirewareWebError("la feature key activa no coincide con la de la CLI")
        _LICENSE_TRIED.pop(dev.id, None)
        return text, None
    except Exception as e:  # noqa: BLE001 - la firma es un extra: el respaldo sigue
        net = isinstance(e, fireware_web.FirewareWebUnreachable)
        why = str(e).rstrip(".")
        repeated = _LICENSE_TRIED.get(dev.id, (0, 0, ""))[2] == why
        _LICENSE_TRIED[dev.id] = (time.time(), LICENSE_RETRY_NET if net else LICENSE_RETRY, why)
        log.warning("Feature key de %s sin firma: %s", dev.name, e)
        if repeated:
            return detail, None
        return detail, (f"{dev.name}: no se pudo leer la firma en la Web UI ({fireware_web.base_url(dev)}): {why}. "
                        "Se guardó el detalle de la CLI; se reintenta en el próximo respaldo pasada "
                        + ("una hora." if net else "un día."))


def _read_ports(conn, device_type: str, config: str = "") -> str | None:
    """Estado de los puertos (enlace, velocidad, módulo SFP) para la ficha del equipo. Nunca hace fallar el respaldo.
    (La configuración recién leída le dice a la OLT ZTE qué uplinks consultar.)"""
    from . import chassis, ports
    out = []
    for mod in (ports, chassis):  # puertos del frente; fuentes y ventiladores de atrás
        try:
            out.append((mod.read(conn, device_type, config) if mod is ports else mod.read(conn, device_type)) or "")
        except Exception as e:  # noqa: BLE001
            log.info("%s (%s): %s", mod.__name__, device_type, e)
    return "\n".join(x for x in out if x) or None


def _take_write_lock(db, device_id: int) -> None:
    """SQLite (WAL): si una transacción empieza leyendo (los SAVEPOINT de las tablas MAC/ARP y de los vecinos leen antes
    de escribir) y otro respaldo escribe en ese momento, SQLite rechaza su escritura AL INSTANTE («database is locked»,
    sin esperar el «timeout»). Con varios respaldos a la vez («Respaldar todos», o el respaldo y una solicitud de cambio)
    el respaldo terminaba en «Internal Server Error» y su versión no se guardaba. Se empieza la transacción escribiendo,
    así espera su turno y todo lo que sigue va en una transacción de escritura."""
    if db.get_bind().dialect.name != "sqlite":
        return
    db.flush()
    db.execute(sql_text("UPDATE devices SET id = id WHERE id = :i"), {"i": device_id})


STEP = threading.local()  # paso del respaldo en curso de este hilo, para «Respaldar todos» (app/bulkbackup.py)


def _step(name: str) -> None:
    cb = getattr(STEP, "cb", None)
    if cb:
        try:
            cb(name)
        except Exception:  # noqa: BLE001 - el progreso nunca hace fallar el respaldo
            pass


# Configuración cortada sin marca de final (2.44.1): el SW-Core-02 del usuario (Junos 21.4, formato «set») entregó la
# configuración a medias en un «Respaldar todos» y se guardó como versión con 70 líneas de menos. Junos no termina en
# «end» como otros, así que la comprobación de END_MARK no lo veía. Dos defensas:
#   * Junos: «show configuration | display set | count» dice cuántas líneas tiene; si llegaron menos, no se guarda.
#   * Todas: si lo leído es justo el principio de la copia anterior (le faltan solo líneas del final), se vuelve a leer
#     una vez en la misma conexión; si la segunda lectura sale igual, es un cambio real y se guarda.
JUNOS_COUNT = "show configuration | display set | count"
CUT_MIN_LINES = 3  # líneas que tienen que faltar al final para sospechar un corte


def _lines(text: str) -> list[str]:
    return [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]


def looks_cut(new: str, old: str) -> bool:
    """Lo nuevo es exactamente el principio de lo anterior y le faltan al menos CUT_MIN_LINES líneas al final."""
    n, o = _lines(new), _lines(old)
    return bool(n) and len(n) <= len(o) - CUT_MIN_LINES and o[:len(n)] == n


def junos_missing(running: str, count_out: str) -> tuple[int, int] | None:
    """(llegaron, tiene) si llegaron menos líneas de las que Junos dice tener («Count: N lines»); si no, None."""
    m = re.search(r"Count:\s*(\d+)\s+lines?", count_out or "")
    if not m:
        return None
    got, total = len(_lines(running)), int(m.group(1))
    return (got, total) if got < total else None


def _drain(conn) -> None:
    """Descarta lo que quedó en la conexión de una lectura cortada (si no, se mezcla con el comando siguiente)."""
    clear = getattr(conn, "clear_buffer", None)
    if clear:
        try:
            clear(backoff=False)
        except Exception:  # noqa: BLE001
            pass


def _read_running(conn, dev: Device, prof, prev_text: str | None) -> str:
    cmd = dev.custom_backup_cmd or prof.backup
    running = conn.send_command(cmd, read_timeout=prof.backup_timeout)
    if prev_text and looks_cut(clean_config(running, prof), prev_text):
        log.warning("Respaldo de %s: la configuración parece cortada al final; se vuelve a leer", dev.name)
        _drain(conn)
        again = conn.send_command(cmd, read_timeout=prof.backup_timeout)
        if len(_lines(again)) > len(_lines(running)):
            running = again
    if prof.key == "juniper_junos" and not dev.custom_backup_cmd and "display set" in cmd:
        try:
            _drain(conn)
            miss = junos_missing(running, conn.send_command(JUNOS_COUNT, read_timeout=120))
        except Exception:  # noqa: BLE001  (un Junos que no acepte «count» no deja de respaldarse)
            miss = None
        if miss:
            raise RuntimeError(f"La configuración llegó incompleta ({miss[0]} de {miss[1]} líneas); "
                               "no se guardó esta versión")
    return running


def _read_raw(db, dev, prof) -> dict:
    """Conectarse al equipo y leer todo lo que guarda un respaldo, sin guardar nada (lo usa también el recolector de una
    sede: lee allá y el servidor central guarda con _store_raw). Lanza la excepción si algo falla."""
    license_warn = None
    parts_raw = None
    if prof.key in HTTP_ONLY:  # SwitchOS: por HTTP, sin SSH
        from . import swos
        if dev.credential is None:
            raise RuntimeError("El dispositivo no tiene credencial asignada")
        cred = (dev.credential.username, decrypt(dev.credential.password_enc) if dev.credential.password_enc else "")
        running, inventory = swos.backup(dev, cred)
        startup = neighbors_raw = ports_raw = license_raw = tables_raw = health_raw = None
    else:
        _step("connect")
        prev_v = latest_version(db, dev.id)
        prev_text = try_decrypt(prev_v.content_enc, "") if prev_v else None
        with connect(dev) as conn:
            _step("read")
            running = _read_running(conn, dev, prof, prev_text)
            startup = conn.send_command(prof.startup, read_timeout=prof.backup_timeout) if prof.startup else None
            inventory = "\n\n".join(conn.send_command(c, read_timeout=60) for c in prof.inventory.split("\n")
                                    if c.strip()) if prof.inventory else None
            more = inventory_followup(prof, inventory)
            if more:
                inventory += "\n\n" + conn.send_command(more, read_timeout=60)
            from . import units
            serial_now = parse_inventory(inventory, prof)["serial"] if inventory else None
            other_unit = units.differ(dev.serial, serial_now)
            parts_raw = units.read_parts(conn, dev, inventory, serial_now)  # OLT ZTE: las series de sus tarjetas
            neighbors_raw = _read_neighbors(conn, dev.device_type)
            ports_raw = _read_ports(conn, dev.device_type, running or "")
            from . import macfind
            tables_raw = macfind.read(conn, dev.device_type)  # tablas MAC y ARP (buscar una MAC o una IP)
            from . import devhealth
            health_raw = devhealth.read(conn, dev.device_type)  # encendido, CPU, disco y temperatura
            if other_unit:  # otro aparato: la licencia guardada es del anterior
                _LICENSE_TRIED.pop(dev.id, None)
            want_license = other_unit or _license_missing(dev, prof)
            license_raw = _read_license(conn, prof) if want_license else None
        if want_license and prof.key == "watchguard_fireware":  # la firma, por la Web UI (ya sin SSH)
            from . import fireware_web
            saved = try_decrypt(dev.license_enc) if dev.license_enc and not other_unit else None
            if license_raw and saved and re.search(prof.license_mark, saved) \
                    and fireware_web.same_key(license_raw, saved):
                license_raw = None  # sigue la misma, ya firmada: no hace falta entrar a la Web UI
            else:
                license_raw, license_warn = _fireware_license(dev, license_raw, other_unit)
    return {"running": running, "startup": startup, "inventory": inventory, "neighbors_raw": neighbors_raw,
            "ports_raw": ports_raw, "tables_raw": tables_raw, "license_raw": license_raw, "license_warn": license_warn,
            "parts_raw": parts_raw, "health_raw": health_raw}


def _int_setting(key: str, default: int) -> int:
    try:
        return int(get_setting(key, str(default)) or default)
    except ValueError:
        return default


def _store_raw(db, dev, prof, raw: dict, trigger: str, username: str | None, report: bool = True) -> str:
    """Guardar lo que se leyó de un equipo: la versión nueva si cambió, inventario, vecinos, puertos, tablas, licencia y
    los avisos. Devuelve "first", "changed", "unchanged" o "error" (salida inválida, incompleta o sin permisos)."""
    running, startup, inventory = raw["running"], raw.get("startup"), raw.get("inventory")
    neighbors_raw, ports_raw, tables_raw = raw.get("neighbors_raw"), raw.get("ports_raw"), raw.get("tables_raw")
    license_raw, license_warn = raw.get("license_raw"), raw.get("license_warn")
    _step("save")
    running = clean_config(running, prof)
    if len(running.strip()) < 10 or device_error(running):
        dev.last_status, dev.last_error = "error", "Salida de configuración vacía o inválida"
        db.commit()
        if report:
            add_event("major", "Respaldo fallido", f"{dev.name}: salida inválida:\n{running[:300]}", dev.id)
        return "error"
    denied = access_denied(running)
    if denied:
        dev.last_status, dev.last_error = "error", denied
        db.commit()
        report and add_event("major", "Respaldo fallido", f"{dev.name}: {denied}", dev.id)
        return "error"
    # salida cortada: paginación activa («--More--»), configuración estilo FastPath sin el «exit» final o
    # plataformas que siempre terminan en «end» y esta vez no
    last = running.rstrip().splitlines()[-1].strip()
    incomplete = re.search(r"(?i)--\s*more\s*--|\(q\)uit|press any key", running) or (
        re.search(r"(?m)^configure$", running) and fastpath_style(running) and last != "exit") or (
        dev.device_type in END_MARK and not dev.custom_backup_cmd and last != END_MARK[dev.device_type])
    if incomplete:
        dev.last_status = "error"
        dev.last_error = "La configuración llegó incompleta (cortada o paginada); no se guardó esta versión"
        db.commit()
        report and add_event("major", "Respaldo fallido", f"{dev.name}: configuración incompleta, no se guardó:\n"
                  f"{running[-300:]}", dev.id)
        return "error"

    sha = hashlib.sha256(compare_text(running).encode()).hexdigest()
    prev = latest_version(db, dev.id)
    prev_text = try_decrypt(prev.content_enc) if prev else ""
    if prev_text is None:  # la versión anterior se cifró con otra clave: no se puede comparar
        prev_text = ""
        add_event("warning", "Versión anterior ilegible",
                  f"{dev.name}: la versión anterior se cifró con otra clave (secret.key); se guarda la actual completa.",
                  dev.id)
    changed = prev is None or (prev.sha256 != sha and not same_config(prev_text, running, prof))
    # otro aparato con la misma dirección (RMA o cambio de equipo): el número de serie ya no es el guardado
    from . import units
    old_serial = dev.serial
    new_serial = units.clean((parse_inventory(inventory, prof)["serial"] if inventory else None) or config_serial(running))
    parts_raw = raw.get("parts_raw")
    serial_changed = replaced_serial(old_serial, new_serial)
    source = units.find_source(db, dev, new_serial) if serial_changed else None
    # la serie de una OLT ZTE es la de su tarjeta de control: con las demás tarjetas iguales es la misma OLT (y si esa
    # serie ya estaba en otra ficha, es un traslado: se trata como otro aparato)
    card_changed = serial_changed and source is None and units.only_control_card(dev, old_serial, new_serial, parts_raw)
    replaced = serial_changed and not card_changed
    # aparato sin confirmar: la plataforma informa su serie y esta vez no se leyó, o se lee por primera vez
    unread = bool(units.key(old_serial)) and not new_serial and bool(
        (prev is not None and prev.serial is not None) or units.stored_serial(dev) or config_serial(prev_text))
    first_read = bool(prev is not None and new_serial and not units.key(old_serial))
    unproven_prev = bool(new_serial and prev is not None and not replaced and not card_changed and (
        prev.serial == "" or units.differ(prev.serial, new_serial)))
    copy_serial = new_serial or ("" if unread else None)
    # firmware con el que se hizo esta copia: del inventario de esta misma conexión o de la configuración (app/fwtag.py)
    from . import fwtag
    fw_now = (parse_inventory(inventory, prof)["os_version"] if inventory else None) or fwtag.config_fw(running)
    result = "unchanged"
    prev_id = prev.id if prev is not None else None
    if changed or replaced:  # otro aparato: su primera copia se guarda aunque tenga la misma configuración
        added, removed = diff_stats(prev_text, running) if prev else (len(running.splitlines()), 0)
        db.add(ConfigVersion(device_id=dev.id, kind="running", content_enc=encrypt(running), sha256=sha,
                             size=len(running), added=added, removed=removed, trigger=trigger,
                             username=username, label=f"{units.NEW_LABEL}{new_serial}"[:128] if replaced else None,
                             fw_version=fw_now, serial=copy_serial))
        if changed:
            result = "changed" if prev else "first"
    elif prev is not None and not prev.fw_version and fw_now:
        # la configuración es la misma de la última copia y esa copia es de antes de registrar el firmware: se le
        # apunta el que se acaba de leer en esta misma conexión (las copias más viejas siguen «sin registrar»)
        prev.fw_version = fw_now
    if not (changed or replaced) and prev is not None and new_serial and not prev.serial:
        prev.serial = new_serial  # misma configuración y serie leída: se le apunta, como el firmware

    if startup is not None:
        startup = clean_config(startup, prof)
        ssha = hashlib.sha256(compare_text(startup).encode()).hexdigest()
        sprev = latest_version(db, dev.id, "startup")
        if sprev is None or sprev.sha256 != ssha or replaced:
            db.add(ConfigVersion(device_id=dev.id, kind="startup", content_enc=encrypt(startup),
                                 sha256=ssha, size=len(startup), trigger=trigger, username=username, fw_version=fw_now,
                                 serial=copy_serial))
        conflict = _normalize_for_compare(startup) != _normalize_for_compare(running)
        new_conflict = conflict and not dev.startup_conflict
        dev.startup_conflict = conflict
    else:
        new_conflict = False

    name = dev.name
    _take_write_lock(db, dev.id)
    unit = {}
    if replaced:  # antes de guardar puertos, licencia e inventario: los que había son del aparato anterior
        if license_raw and dev.license_enc and license_raw == try_decrypt(dev.license_enc):
            license_raw = None
        unit = units.replace(db, dev, old_serial, new_serial, source, prev_id)
        REPLACED.add(dev.id)
    elif card_changed:
        db.flush()
        units.rename(db, dev.id, old_serial, new_serial)
    if parts_raw:
        dev.unit_parts = parts_raw
    if tables_raw:
        try:
            from . import macfind
            with db.begin_nested():
                macfind.store(dev.id, tables_raw, db)
        except Exception as e:  # noqa: BLE001 - las tablas nunca hacen fallar el respaldo
            log.warning("tablas MAC/ARP de %s: %s", name, e)
    if neighbors_raw is not None:
        from . import topology
        nbrs = topology.parse(neighbors_raw, dev.device_type)
        # el propio equipo como vecino (un lazo: CDP/LLDP que vuelve por otro puerto, «S-1.lab.local» visto desde
        # S-1) no es un vecino: no se dibuja ni da la alarma «Vecino perdido» cuando se deja de ver. Se reconoce por
        # el nombre y una IP del propio equipo: la de gestión o una de su configuración (CDP anuncia la de otra
        # interfaz, p. ej. la Vlan1). Dos MikroTik de fábrica se llaman igual y sí son vecinos.
        me = (dev.name or "").split(".")[0].lower()

        def _own_ip(ip):
            return bool(ip) and (ip == dev.host or bool(re.search(rf"(?<![\d.]){re.escape(ip)}(?![\d.])", running or "")))
        # (o el nombre con su dominio, «S-1.lab.local»: CDP lo anuncia así y la IP puede ser una que ya no tiene)
        nbrs = [n for n in nbrs if not (me and (n.get("remote_name") or "").split(".")[0].lower() == me
                                        and (_own_ip(n.get("remote_ip")) or "." in (n.get("remote_name") or "")))]
        dev.neighbors = json.dumps(nbrs)
        try:  # aviso de vecino nuevo o perdido (app/nbwatch.py)
            from . import nbwatch
            with db.begin_nested():
                nbwatch.update(db, dev, nbrs, running)
        except Exception as e:  # noqa: BLE001 - nunca hace fallar el respaldo
            log.warning("vecinos nuevos o perdidos de %s: %s", name, e)

    rear = None
    try:
        prev_rear = json.loads(dev.ports).get("rear") if dev.ports else None
    except (ValueError, AttributeError):
        prev_rear = None
    if prof.key not in HTTP_ONLY:  # puertos y su estado, para la ficha del equipo
        from . import ports as ports_mod
        mdl = (parse_inventory(inventory, prof)["model"] if inventory else None) or dev.model
        from . import chassis
        praw, _, craw = (ports_raw or "").partition(chassis.MARK)
        plist, has_status = ports_mod.parse(praw, dev.device_type, running, mdl)
        rear = chassis.parse(chassis.MARK + craw if craw else None, dev.device_type)
        dev.ports = json.dumps({"at": now().isoformat(), "status": has_status, "ports": plist, "rear": rear,
                                "raw": (ports_raw or "")[-12000:]}) if plist or any(rear.values()) else None
        if plist and has_status:  # cuándo tuvo enlace cada puerto por última vez (informe «Puertos sin uso»)
            from . import netreports
            dev.port_seen, dev.port_seen_since = netreports.track(dev.port_seen, dev.port_seen_since, plist)

    # solo se lee si falta (_license_missing); la misma que ya estaba guardada no se vuelve a guardar
    new_license = bool(license_raw) and license_raw != (try_decrypt(dev.license_enc) if dev.license_enc else None)
    if new_license:
        dev.license_enc, dev.license_at = encrypt(license_raw), now()

    old_fw = dev.os_version
    if inventory:
        inv = parse_inventory(inventory, prof)
        # otra versión de firmware: las últimas copias de la anterior quedan protegidas (app/fullcopy.py)
        from . import fullcopy
        if not replaced and inv["os_version"] and dev.os_version and fullcopy.fw_key(inv["os_version"]) != fullcopy.fw_key(dev.os_version):
            try:
                with db.begin_nested():
                    fullcopy.firmware_changed(db, dev, dev.os_version, inv["os_version"], new_serial)
                FW_CHANGED.add(dev.id)
            except Exception as e:  # noqa: BLE001 - nunca hace fallar el respaldo
                log.warning("copias protegidas de %s: %s", dev.name, e)
        dev.os_version = inv["os_version"] or dev.os_version
        # sin modelo en el inventario (EdgeSwitch de chip Realtek): la cabecera de su configuración lo dice
        sysdesc = re.search(r"(?m)^! System Description:\s*(?:RTK\s+)?(\S+)", running)
        dev.model = inv["model"] or (sysdesc.group(1) if sysdesc else None) or dev.model
        dev.inventory_raw_enc = encrypt(inventory)
    elif replaced:
        dev.inventory_raw_enc = None
    if new_serial:  # una lectura sin valor («N/A», «00000000») no borra la serie buena
        dev.serial = new_serial

    health_alerts = []
    if prof.key not in HTTP_ONLY:  # salud: encendido, CPU, disco, temperatura; fuentes y ventiladores que pasan a fallar
        try:
            from . import chassis, devhealth, fullcopy
            cur = devhealth.parse(inventory, raw.get("health_raw"), (ports_raw or "").partition(chassis.MARK)[2])
            prev = json.loads(dev.health) if dev.health and not replaced else None
            at = now()
            if cur:
                cur["at"] = at.isoformat()
            dev.health = json.dumps(cur) if cur else (None if replaced else dev.health)
            if get_setting("health_alerts", "1") == "1":
                fw_changed = bool(old_fw and dev.os_version and fullcopy.fw_key(old_fw) != fullcopy.fw_key(dev.os_version))
                health_alerts = devhealth.alerts(dev.name, prev, cur, at, fw_changed, None if replaced else prev_rear, rear,
                                                 _int_setting("health_disk_pct", 90), _int_setting("health_temp_c", 80))
        except Exception as e:  # noqa: BLE001 - nunca hace fallar el respaldo
            log.warning("salud de %s: %s", dev.name, e)

    new_drift = False
    if dev.baseline_version_id:
        base = db.get(ConfigVersion, dev.baseline_version_id)
        base_text = try_decrypt(base.content_enc) if base is not None else None
        drift = base is not None and base.sha256 != sha and (base_text is None or not same_config(base_text, running, prof))
        new_drift = drift and not dev.baseline_drift
        dev.baseline_drift = drift

    dev.last_status, dev.last_error, dev.last_backup_at = "ok", None, now()
    db.commit()
    if replaced:
        add_event("warning", "Equipo reemplazado",
                  f"{dev.name} ({dev.host}): cambió el número de serie {old_serial} → {new_serial}. Es otro aparato "
                  "con la misma dirección (RMA o cambio de equipo)."
                  + units.origin_text(dev, source, old_serial, new_serial)
                  + " Su configuración se guardó como una versión nueva, marcada «equipo nuevo»"
                  + (": la diferencia con la anterior es entre dos aparatos distintos." if result == "changed" else ".")
                  + " La última copia de configuración" + (" y la última copia completa" if unit.get("files") else "")
                  + " del aparato anterior quedan protegidas, y no se puede revertir a ellas en este."
                  + {"cleared": " La línea base era del anterior: marque una para este.",
                     "restored": " Volvió la línea base que tenía este aparato."}.get(unit.get("baseline"), "")
                  + " Revise que tenga la configuración que corresponde.", dev.id)
        audit(username or "sistema", "device_replaced", f"{dev.name}: serie {old_serial} → {new_serial}"
              + (f" (de «{source.name}»)" if source is not None else ""))
        if prof.license_cmd:
            from .db import set_setting
            set_setting(f"license_warned_{dev.id}", "{}")  # los avisos de vencimiento dados eran de la otra licencia
    if card_changed:
        add_event("warning", "Tarjeta de control cambiada",
                  f"{dev.name} ({dev.host}): la serie pasó de {old_serial} a {new_serial}, pero sus otras tarjetas son "
                  "las mismas: es la misma OLT con otra tarjeta de control. Su historial y su línea base siguen.", dev.id)
        audit(username or "sistema", "device_card_changed", f"{dev.name}: serie {old_serial} → {new_serial}")
    if new_license:
        add_event("info", f"{prof.license_label} guardada",
                  f"{dev.name}: se guardó su {prof.license_label.lower()} (una sola vez; se descarga desde la ficha).",
                  dev.id)
    if license_warn:
        add_event("warning", f"{prof.license_label} sin firma", license_warn, dev.id)
    if new_drift:
        add_event("warning", "Desviación de línea base",
                  f"{dev.name}: la configuración actual ya no coincide con la línea base.", dev.id)
    for sev, msg in health_alerts:
        add_event(sev, "Salud del equipo", msg, dev.id)
    # los eventos se registran después del commit para no competir por el lock de SQLite
    if new_conflict:
        add_event("warning", "Conflicto arranque/ejecución",
                  f"{dev.name}: la configuración en ejecución no está guardada en startup.", dev.id)

    if result == "changed":
        diff = "\n".join(diff_lines(prev_text, running)[:200])
        # releer las opciones: pueden haber cambiado mientras se conectaba al equipo
        db.refresh(dev, ["auto_rollback", "maintenance_until"])
        in_maintenance = dev.maintenance_until and dev.maintenance_until > now()
        log.info("Cambio en %s [%s]: +%s/-%s; reversión automática=%s, mantenimiento=%s",
                 dev.name, trigger, added, removed, dev.auto_rollback, bool(in_maintenance))
        sev = "info" if trigger == "push" else "warning"
        add_event(sev, "Cambio de configuración",
                  f"{dev.name} ({dev.host}) cambió [{trigger}]. +{added}/-{removed} líneas"
                  + (" (contra la configuración del equipo anterior: se reemplazó el aparato)" if replaced else "")
                  + f"\n\n{diff}", dev.id)
        # equipo reemplazado: no se le aplica sola la configuración del aparato anterior; lo decide el operador
        from . import prohooks
        site = prohooks.site_of(dev.id)
        would_revert = dev.auto_rollback and trigger in ("syslog", "scheduled") and not in_maintenance and not replaced
        why = ("no se pudo leer su número de serie en este respaldo" if unread
               else "su número de serie se leyó por primera vez" if first_read
               else "cambió su tarjeta de control" if card_changed
               else "la copia anterior no se sabe si es de este mismo aparato" if unproven_prev else "")
        if would_revert and why:  # sin saber que es el mismo aparato no se le aplica sola la configuración anterior
            add_event("warning", "Reversión automática en pausa",
                      f"{dev.name}: hubo un cambio y no se revirtió solo porque {why}. Revise el cambio a mano.", dev.id)
        elif site and would_revert:
            add_event("warning", "Reversión automática no disponible",
                      f"{dev.name}: se respalda desde el recolector de {site}; la reversión automática necesita llegar al "
                      "equipo desde este servidor. Revise el cambio a mano.", dev.id)
        elif would_revert:
            # se ejecuta en otro hilo: este todavía tiene el lock del dispositivo
            jobs.submit(_auto_rollback, dev.id, dev.name, dev.device_type, dev.host, running, prev_text)
    if result in ("changed", "first"):  # copia en Git (si está activada en Ajustes)
        from . import gitexport
        who = f" por {username}" if username else ""
        msg = (f"{dev.name}: +{added}/-{removed} líneas [{trigger}{who}]" if result == "changed"
               else f"{dev.name}: primer respaldo [{trigger}{who}]")
        jobs.submit(gitexport.on_new_version, dev.id, msg)
    if result == "first" and dev.os_version:  # equipo nuevo: su firmware disponible, sin esperar al día siguiente
        from . import fwupdates
        jobs.submit(fwupdates.check_new, dev.id)

    return result


def _backup_device(device_id: int, trigger: str, username: str | None, report: bool = True) -> str:
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        if dev is None:
            return "missing"
        prof = get_profile(dev.device_type)
        try:
            raw = _read_raw(db, dev, prof)
        except Exception as e:  # noqa: BLE001
            dev.last_status, dev.last_error = "error", (str(e) or repr(e))[:2000]
            db.commit()
            if report:
                add_event("major", "Respaldo fallido", f"{dev.name} ({dev.host}): {e}", dev.id)
            return "error"
        result = _store_raw(db, dev, prof, raw, trigger, username, report)
    if result == "error":
        return result
    run_compliance(device_id)
    try:  # servicios de la licencia por vencer (app.licenses); un fallo aquí no estropea el respaldo
        from . import licenses
        licenses.check(device_id)
    except Exception as e:  # noqa: BLE001
        log.warning("Vencimiento de licencia de %s: %s", device_id, e)
    return result


def store_remote(device_id: int, raw: dict, trigger: str = "scheduled", username: str | None = None) -> str:
    """Un respaldo que leyó el recolector de una sede (módulo Pro «Recolectores por sede»): se guarda igual que uno
    hecho desde aquí. raw trae lo mismo que _read_raw, o {"error": "…"} si el recolector no pudo leer el equipo."""
    lock = device_lock(device_id)
    if not lock.acquire(timeout=300):
        return "busy"
    try:
        with SessionLocal() as db:
            dev = db.get(Device, device_id)
            if dev is None:
                return "missing"
            if raw.get("error") or not isinstance(raw.get("running"), str):
                err = str(raw.get("error") or "El recolector no mandó la configuración")[:2000]
                dev.last_status, dev.last_error = "error", err
                db.commit()
                add_event("major", "Respaldo fallido", f"{dev.name} ({dev.host}): {err}", dev.id)
                return "error"
            clean = {k: (v if isinstance(v, str) else None) for k, v in raw.items() if k in (
                "running", "startup", "inventory", "neighbors_raw", "ports_raw", "tables_raw", "license_raw", "license_warn",
                "parts_raw", "health_raw")}
            result = _store_raw(db, dev, get_profile(dev.device_type), clean, trigger, username, True)
        if result != "error":
            run_compliance(device_id)
            try:
                from . import licenses
                licenses.check(device_id)
            except Exception as e:  # noqa: BLE001
                log.warning("Vencimiento de licencia de %s: %s", device_id, e)
        return result
    finally:
        lock.release()


def _auto_rollback(dev_id: int, dev_name: str, device_type: str, host: str, current: str, target: str):
    cmds, notes = rollback_plan(current, target, get_profile(device_type), host)
    if cmds is None:
        add_event("critical", "Reversión automática no disponible",
                  f"{dev_name}: hubo un cambio no autorizado, pero {notes[0]}", dev_id)
        return
    log.info("Reversión automática de %s: %d comandos", dev_name, len(cmds))
    if notes:
        add_event("warning", "Reversión automática: revisar a mano", f"{dev_name}:\n" + "\n".join(notes), dev_id)
    if not cmds:
        return
    try:
        out = push_commands(dev_id, cmds)
        add_event("critical", "Reversión automática",
                  f"{dev_name}: cambio no autorizado revertido ({len(cmds)} comandos).\n{out[-1500:]}", dev_id)
        backup_device(dev_id, "push", "auto-rollback")
    except Exception as e:  # noqa: BLE001
        add_event("critical", "Reversión automática fallida", f"{dev_name}: {e}", dev_id)


def backup_many(device_ids: list[int], trigger="scheduled", username=None) -> dict:
    results = list(pool.map(lambda i: backup_device(i, trigger, username), device_ids))
    summary: dict[str, int] = {}
    for r in results:
        summary[r] = summary.get(r, 0) + 1
    return summary


def device_ids(group_id: int | None = None, only_enabled=True) -> list[int]:
    with SessionLocal() as db:
        q = select(Device.id)
        if only_enabled:
            q = q.where(Device.enabled.is_(True))
        if group_id:
            q = q.where(Device.group_id == group_id)
        return list(db.scalars(q))


# --------------------------------------------------------------------------- cambios
def push_commands(device_id: int, commands: list[str], exec_mode=False) -> str:
    if exec_mode:
        return _push(device_id, commands, True)
    try:
        return _push(device_id, commands, False)
    except Exception:
        end_maintenance(device_id)  # si falló no habrá respaldo post-cambio que cierre la ventana
        raise


# Respuestas con las que los equipos rechazan un comando, por fabricante:
#   Cisco/Arista/Dell/Allied/Extreme («% Invalid input», «%% Invalid»), HP Comware/Mellanox/A10 («% Unrecognized»),
#   Huawei («Error: Unrecognized command»), Juniper («syntax error», «unknown command», «error: ...»),
#   MikroTik («bad command name», «expected end of command», «failure: ...», «input does not match», «no such item»,
#   «invalid value for …», «ambiguous value», «already have such …», «value of … out of range»),
#   FortiGate («Command fail. Return code», «Unknown action», «entry not found», «value parse error»),
#   Palo Alto («Invalid syntax», «Server error»), Nokia SR OS («MINOR:/MAJOR:»), Cisco IOS-XR («!!% ...»),
#   VyOS/EdgeRouter («Set failed», «Invalid command»), Check Point («CLINFR0329 Invalid command»),
#   Broadcom FastPath/EdgeSwitch/Netgear/Dell N («Failed to ...», «An invalid ...»), HP ProCurve («Invalid input:»).
DEVICE_ERROR = re.compile(
    r"(?im)^\s*(%+\s*(Invalid|Incomplete|Ambiguous|Unrecognized|Unknown|Error|Bad|Wrong|Failed|Cannot)|!!%|"
    # («Failed to generate persistent self-signed certificate» es un aviso de IOS sin NVRAM para el certificado: el
    # comando se aplica igual. «Command rejected: …» sí es un rechazo de Cisco, p. ej. «switchport mode trunk» con la
    # encapsulación en «Auto»)
    r"syntax error|unknown command|error:|Error\b|Failed to (?!generate persistent self-signed)|An invalid |"
    r"Command rejected|Invalid (input|command|syntax|value)|VLAN does not exist|"
    r"Incomplete command|Unrecognized command|Command not found|Command fail|Unknown action|bad command name|"
    r"expected end of command|failure:|input does not match|entry not found|value parse error|Server error|"
    r"no such item|invalid value|ambiguous value|already have|value of \S+ out of range|missing value|bad argument|"
    r"(MINOR|MAJOR|CRITICAL): |CLINFR\d+|(Set|Delete|Commit) failed|Cannot |Unable to |Incorrect usage)")
SAVE_CMD = re.compile(r"(?i)(write( memory)?|wr( mem)?|copy run(ning-config)? start(up-config)?)")
# fin de la respuesta a un comando: el prompt del equipo (# > $ ]) o una pregunta de confirmación
PROMPT_END = r"([#>$\]]\s*$|\[confirm\]\s*$|[\[(](y/n|yes/no|Y/N)[\])]\s*[?:]?\s*$)"
CONFIRM = re.compile(r"(\[confirm\]|[\[(](y/n|yes/no|Y/N)[\])])\s*[?:]?\s*$")
# cómo descartar cambios sin confirmar en plataformas con «commit» si algo falla a mitad
DISCARD = {"juniper_junos": "rollback 0", "juniper": "rollback 0", "cisco_xr": "abort", "cisco_viptela": "abort",
           "vyos": "discard", "ubiquiti_edgerouter": "discard", "huawei_vrpv8": "abort", "nokia_srl": "discard now",
           "paloalto_panos": "revert config"}


# Red de seguridad del propio equipo mientras se aplican cambios:
#  * MikroTik: «modo seguro» (Ctrl+X). Si algo falla, OpenNCCM cierra la sesión sin liberarlo y RouterOS deshace solo
#    todo lo aplicado; si la conexión se corta a mitad (p. ej. un cambio deja sin acceso), también.
#  * Junos: «commit confirmed 5». OpenNCCM vuelve a conectar y confirma; si no puede (el cambio cortó el acceso), el
#    equipo vuelve solo a la configuración anterior en 5 minutos, sin reiniciar.
SAFE_MODE = {"mikrotik_routeros"}
HTTP_ONLY = _HTTP_ONLY  # sin SSH: solo respaldo por HTTP
CONFIRMED = {"juniper_junos", "juniper"}
CONFIRM_MINUTES = 5


def _mikrotik_safe_mode(conn, take: bool) -> str:
    """Toma o libera el modo seguro (Ctrl+X). Se comprueba por el prompt, que lleva «<SAFE>» mientras está activo
    (RouterOS 7 responde «Taking Safe Mode session... Success!»; RouterOS 6, «[Safe Mode taken]»)."""
    conn.clear_buffer()
    conn.write_channel("\x18")
    out = ""
    try:
        # al tomarlo se espera el prompt con «<SAFE>»; al liberarlo, el prompt normal «] >»
        want = r"<SAFE>\s*$" if take else r"\]\s*>\s*$"
        out = conn.read_until_pattern(pattern=rf"(?:{want}|(?i:already taken|failed))", read_timeout=20)
    except Exception as e:  # noqa: BLE001
        out += str(e)
    last = out.strip().splitlines()[-1] if out.strip() else ""
    active = "<SAFE" in last
    if active != take:
        what, after = (("activar", "No se aplicó ningún cambio.") if take else
                       ("liberar", "Al cerrar la sesión, RouterOS deshace los cambios aplicados."))
        raise RuntimeError(f"No se pudo {what} el modo seguro de RouterOS (Ctrl+X): {out.strip()[-300:]}\n{after}")
    return out + ("\n[modo seguro activado]" if take else "\n[modo seguro liberado: cambios conservados]")


def _mikrotik_safe_undo(conn) -> None:
    """Sale del modo seguro deshaciendo los cambios (Ctrl+D). RouterOS 7 también los deshace al cortar la sesión;
    RouterOS 6 no siempre, por eso se pide de forma explícita."""
    try:
        conn.write_channel("\x04")
        time.sleep(3)
        conn.read_channel()
    except Exception:  # noqa: BLE001 - la sesión puede haberse cerrado ya: también deshace los cambios
        pass


ROS_PROGRESS = re.compile(r"-- \[Q quit\|D dump\|C-z pause\]\s*$")


def _ros_wait_progress(conn, resp: str) -> str:
    """RouterOS 6 muestra el avance de algunos comandos («/certificate sign» → «progress: …» y «-- [Q quit|D dump|C-z
    pause]»). Esa línea termina en «]» y parecía el prompt: el comando siguiente se escribía en la pantalla de avance y
    se perdía, y la solicitud terminaba «bien» sin haberlo aplicado (visto en un CHR 6.49 con la receta de HTTPS). Se
    sigue leyendo hasta que vuelve el prompt de verdad («[admin@R1] >» o «… <SAFE>»)."""
    if not ROS_PROGRESS.search(resp):
        return resp
    try:
        resp += conn.read_until_pattern(pattern=r"\]\s*(?:<SAFE>|>)\s*$", read_timeout=300)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"El equipo no terminó el comando (seguía mostrando su avance):\n{resp.strip()[-500:]}\n{e}") from e
    return resp


ONLY_PROMPT = re.compile(r"\s*[^\s#>$\]]*(\([^)]*\))?[#>$\]]\s*")


def _late_prompt(conn, cmd: str, resp: str) -> str:
    """El prompt de antes del comando a veces llega tarde (el de «configure terminal») y se tomaba como la respuesta
    del comando: el rechazo del equipo llegaba después, quedaba en la salida del «end» y la solicitud terminaba «bien»
    sin haberlo aplicado (VOSS 9.3: «vlan create 199 …» → «Error: The specified VLAN ID is invalid or already in use»).
    Si solo se leyó un prompt, sin el eco del comando, se sigue leyendo hasta el prompt de después del comando."""
    head = cmd.strip()[:20]
    if not head or head in resp or not ONLY_PROMPT.fullmatch(resp):
        return resp
    try:
        return resp + conn.read_until_pattern(pattern=re.escape(head) + r"[\s\S]*?" + PROMPT_END, read_timeout=30)
    except Exception:  # noqa: BLE001 - el equipo no repite el comando: se queda con lo leído
        return resp


# en FastPath son del modo privilegiado (van antes de «configure» en la configuración; en «configure» dan «Invalid
# input»: visto en un EdgeSwitch 16 150W con 1.9.3 con la receta «Activar SSH y HTTPS»)
FP_EXEC_ONLY = re.compile(r"(?i)^(no\s+)?(hostname|ip ssh server|ip ssh protocol|ip http (secure-)?server|"
                          r"ip http secure-protocol|ip telnet server)\b")
FP_EXEC = re.compile(r"(?i)^(show|write|copy|ping|traceroute|clear|reload)\b|" + FP_EXEC_ONLY.pattern[4:])
FP_SUBMODE = re.compile(r"(?i)^(interface|line|router|policy-map|class-map|ip access-list|mac access-list)\b")


def fastpath_modes(commands: list[str]) -> list[str]:
    """FastPath (EdgeSwitch, UniFi Switch, Netgear): la solicitud se aplica dentro de «configure», pero las VLAN se
    crean en «vlan database», que se abre desde el modo privilegiado. Se mandaba «vlan database» dentro de «configure»
    y el switch lo ignoraba: «vlan 210» daba «VLAN does not exist.» y la receta «Crear una VLAN» fallaba (visto en un
    EdgeSwitch 16 150W con 1.9.3). Aquí se sale de «configure» antes de «vlan database» y se vuelve a entrar después,
    y se quitan el «enable» y el «configure» del principio que traen las recetas (la solicitud ya está en ese modo)."""
    out, mode, depth = [], "config", 0
    for raw in commands:
        c = raw.strip()
        lc = c.lower()
        if lc == "enable":
            continue
        if lc in ("configure", "configure terminal", "conf t"):
            if mode != "config":
                out.append(raw)
                mode, depth = "config", 0
            continue
        if lc == "vlan database":
            if mode == "config":
                out += ["exit"] * (depth + 1)
            out.append(raw)
            mode, depth = "vlan", 0
            continue
        if lc in ("exit", "end"):
            if mode == "vlan":
                out.append(raw)
                mode = "exec"
            elif mode == "config" and depth:
                out.append(raw)
                depth -= 1
            elif mode == "config":
                out.append(raw)
                mode = "exec"
            continue  # (en el modo privilegiado un «exit» cerraría la sesión: no se manda)
        if mode == "config" and FP_EXEC_ONLY.match(c):
            out += ["exit"] * (depth + 1)
            mode, depth = "exec", 0
        if mode == "exec" and not FP_EXEC.match(c):
            out.append("configure")
            mode, depth = "config", 0
        if mode == "config" and FP_SUBMODE.match(c):
            depth += 1
        out.append(raw)
    return out


def _push_stepwise(conn, commands: list[str], prof) -> str:
    """Envía los comandos de uno en uno y se detiene en el primero que el equipo rechace.

    Se lee la respuesta de cada comando hasta el prompt, así se sabe exactamente cuál falló, no se envían los
    siguientes y no se guarda (write memory / commit). En plataformas con commit se descartan los cambios
    pendientes para no dejarlos a medias en la configuración candidata."""
    out = conn.config_mode()
    if getattr(prof, "family", None) == FASTPATH:
        commands = fastpath_modes(commands)
    for i, cmd in enumerate(commands):
        if getattr(prof, "family", None) in (IOS, FASTPATH) and SAVE_CMD.fullmatch(cmd.strip()):
            # «write memory» en el modo de configuración da «% Invalid input» (receta «Guardar la configuración» en un
            # IOSvL2); OpenNCCM ya guarda al terminar, así que no se manda
            out += f"\n{cmd.strip()}  (se guarda al terminar)"
            continue
        resp = conn.send_command(cmd, expect_string=PROMPT_END, read_timeout=180, strip_prompt=False,
                                 strip_command=False, cmd_verify=False)
        resp = _late_prompt(conn, cmd, resp)
        resp = _ros_wait_progress(conn, resp)
        out += f"\n{resp}"
        problem = None
        if DEVICE_ERROR.search(resp):
            problem = "rechazó"
        elif CONFIRM.search(resp):
            problem = "pidió una confirmación para"
        if problem:
            done = "\n".join(commands[:i]) or "(ninguno)"
            note = "NO se guardó la configuración (write memory)."
            if prof.commit:
                discard = DISCARD.get(prof.key)
                try:
                    if discard:
                        conn.send_command(discard, expect_string=PROMPT_END, read_timeout=60, cmd_verify=False)
                    note = ("NO se hizo commit" + (f" y se descartaron los cambios pendientes («{discard}»)."
                                                   if discard else "; revise la configuración candidata del equipo."))
                except Exception:  # noqa: BLE001
                    note = "NO se hizo commit; revise la configuración candidata del equipo."
            raise RuntimeError(
                f"El equipo {problem} el comando «{cmd}» (n.º {i + 1} de {len(commands)}):\n{resp.strip()}\n\n"
                f"Se detuvo ahí y {note} Comandos ya aplicados:\n{done}")
    _refresh_prompt(conn)
    if not prof.commit:
        try:
            out += conn.exit_config_mode()
        except Exception:  # noqa: BLE001 - algunos comandos dejan el equipo fuera del modo configuración
            pass
    return out


def _refresh_prompt(conn) -> None:
    """Si un comando cambió el nombre del equipo («hostname», «sys name»…), el prompt ya no es el de la conexión y netmiko
    esperaría el viejo al salir del modo configuración y al guardar: la solicitud fallaba y la configuración quedaba sin
    guardar (visto en un VOSS 5520: «5520-24T-FabricEngine:1#» pasó a «VSP-LAB-1:1#»). Se vuelve a leer el prompt."""
    try:
        prompt = conn.find_prompt(pattern=r"[#>]\s*$").strip()
    except Exception:  # noqa: BLE001
        return
    if not prompt or prompt[-1] not in "#>" or prompt.startswith("["):  # RouterOS («[admin@x] >») no lo necesita
        return
    old = getattr(conn, "base_prompt", "") or ""
    if old and prompt.startswith(old):  # sigue el mismo nombre (con o sin el modo: «(SW) (Config)#», «R1(config-if)#»)
        return
    base = re.sub(r"(\s*\((?:config|conf|interface|if|vlan|line|router)[^)]*\))+$", "", prompt[:-1].strip(), flags=re.I).strip()
    if base and base != old:
        log.info("El prompt cambió de %r a %r (nombre del equipo nuevo)", conn.base_prompt, base)
        conn.base_prompt = base


def _push(device_id: int, commands: list[str], exec_mode: bool) -> str:
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        prof = get_profile(dev.device_type)
        if prof.key in HTTP_ONLY:
            raise RuntimeError(f"{prof.label} no admite cambios por comandos: se configura desde su interfaz web.")
        if not exec_mode:
            # ventana máxima por si el proceso muere; normalmente se cierra al terminar el respaldo post-cambio
            dev.maintenance_until = now() + timedelta(minutes=5)
            db.commit()
        if exec_mode:
            with connect(dev) as conn:
                out = []
                for c in commands:
                    out.append(f"### {c}\n" + conn.send_command(c, read_timeout=180))
                return "\n".join(out)
        return apply_config(dev, commands)


# Cisco IOS / IOS-XE: «write memory» pide confirmar si la configuración guardada es de otra versión del sistema
# («Overwrite the previous NVRAM configuration?[confirm]»: la primera vez tras actualizar el firmware). netmiko esperaba
# el prompt, la solicitud fallaba por tiempo y el cambio quedaba aplicado sin guardar (visto en un 7200 15.3(3)XB12).
SAVE_CONFIRM = {"cisco_ios", "cisco_xe", "cisco_ios_telnet", "cisco_xe_telnet"}


def save_config(conn, prof) -> str:
    """Guarda la configuración tras un cambio y, en IOS, contesta la confirmación de «write memory» (solo confirma ESE
    guardado). Plataformas sin «save_config» en netmiko: nada."""
    if prof.key in SAVE_CONFIRM:
        out = conn.send_command("write memory", expect_string=r"(\[confirm\]|\[OK\]|[#>]\s*$)", read_timeout=180,
                                strip_prompt=False, strip_command=False, cmd_verify=False)
        if re.search(r"\[confirm\]\s*$", out):
            out += conn.send_command("\n", expect_string=r"(\[OK\]|[#>]\s*$)", read_timeout=180, strip_prompt=False,
                                     cmd_verify=False)
        return out
    try:
        return conn.save_config()
    except (NotImplementedError, AttributeError):
        return ""


def apply_config(dev: Device, commands: list[str]) -> str:
    """Aplica comandos de configuración con la red de seguridad del equipo (modo seguro, commit confirmed), se detiene
    en el primero que el equipo rechace y guarda. «dev» puede ser un equipo que no está en OpenNCCM (restaurar una
    copia en otro equipo): solo se usan su dirección, puerto, tipo y credencial."""
    prof = get_profile(dev.device_type)
    confirmed = prof.key in CONFIRMED
    with connect(dev) as conn:
        safe = prof.key in SAFE_MODE
        out = _mikrotik_safe_mode(conn, True) if safe else ""
        try:
            out += _push_stepwise(conn, commands, prof)
        except Exception:
            if safe:  # deshacer todo lo aplicado en modo seguro antes de cerrar la sesión
                _mikrotik_safe_undo(conn)
            raise
        if safe:
            out += _mikrotik_safe_mode(conn, False)
        try:
            if confirmed:
                out += "\n" + conn.commit(confirm=True, confirm_delay=CONFIRM_MINUTES)
            elif prof.commit:
                out += "\n" + conn.commit()
        except Exception as e:
            # el commit falló (p. ej. «statements constraint check failed»): lo aplicado sigue en la configuración
            # candidata, que en Junos es la misma para todas las sesiones, y el siguiente cambio de cualquiera lo
            # arrastraba y fallaba igual (vQFX 19.4: la receta «Cambiar el nombre» tras una restauración fallida).
            # Se descarta antes de avisar.
            discard = DISCARD.get(prof.key)
            note = "NO se hizo commit"
            if discard:
                try:
                    conn.send_command(discard, expect_string=PROMPT_END, read_timeout=60, cmd_verify=False)
                    note += f" y se descartaron los cambios pendientes («{discard}»)"
                except Exception:  # noqa: BLE001
                    note += "; revise la configuración candidata del equipo"
            raise RuntimeError(f"{e}\n\n{note}.") from e
        if prof.commit:
            try:
                conn.exit_config_mode()
            except Exception:  # noqa: BLE001
                pass
        if prof.save and not confirmed:
            out += "\n" + save_config(conn, prof)
    if confirmed:
        # volver a entrar demuestra que el cambio no cortó el acceso; entonces se confirma
        try:
            with connect(dev) as conn:
                conn.config_mode()
                out += "\n" + conn.commit()
                try:
                    conn.exit_config_mode()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"El cambio se aplicó con «commit confirmed {CONFIRM_MINUTES}», pero OpenNCCM no pudo volver a "
                f"conectar para confirmarlo ({e}). Si el cambio cortó el acceso, el equipo volverá solo a la "
                f"configuración anterior en {CONFIRM_MINUTES} minutos.") from e
    return out


_jinja = SandboxedEnvironment(trim_blocks=True, lstrip_blocks=True)


def template_vars(body: str) -> list[str]:
    """Variables propias de una plantilla (las que no da OpenNCCM, como «device»): «interface {{ puerto }}» → ["puerto"].
    [] si no es Jinja válido (eso lo avisa quien la ejecuta)."""
    from jinja2 import meta
    try:
        return sorted(meta.find_undeclared_variables(_jinja.parse(body or "")) - {"device"})
    except Exception:  # noqa: BLE001
        return []


def render_strict(body: str, dev: Device, variables: dict) -> str:
    """Como render_commands, pero una variable sin valor es un error (jinja2.UndefinedError) y no queda en blanco."""
    from jinja2 import StrictUndefined
    env = SandboxedEnvironment(trim_blocks=True, lstrip_blocks=True, undefined=StrictUndefined)
    return env.from_string(body).render(
        device={"name": dev.name, "host": dev.host, "model": dev.model, "os_version": dev.os_version,
                "serial": dev.serial, "location": dev.location, "device_type": dev.device_type,
                "group": dev.group.name if dev.group else ""},
        **variables)


def render_commands(body: str, dev: Device, variables: dict) -> list[str]:
    text = _jinja.from_string(body).render(
        device={"name": dev.name, "host": dev.host, "model": dev.model, "os_version": dev.os_version,
                "serial": dev.serial, "location": dev.location, "device_type": dev.device_type,
                "group": dev.group.name if dev.group else ""},
        **variables)
    return [l for l in text.splitlines() if l.strip()]


def run_due_changes():
    """Cada minuto: las solicitudes aprobadas para una hora (ventana de mantenimiento) que ya llegó."""
    with SessionLocal() as db:
        due = [c.id for c in db.scalars(select(ChangeRequest).where(ChangeRequest.status == "approved",
                                                                     ChangeRequest.run_at.is_not(None),
                                                                     ChangeRequest.run_at <= now()))]
    for cid in due:
        with SessionLocal() as db:
            c = db.get(ChangeRequest, cid)
            c.run_at = None  # una sola vez
            db.commit()
        jobs.submit(execute_change_request, cid)


class UnitChanged(RuntimeError):
    """La reversión era para otro aparato: no se envía."""


def _push_rollback(device_id: int, commands: list[str]) -> str:
    from . import units
    lock = device_lock(device_id)  # una sola sesión a la vez en el equipo (una OLT admite pocas por Telnet)
    if not lock.acquire(timeout=300):
        raise RuntimeError("El equipo está ocupado con otra tarea")
    try:
        units.verify_live(device_id)  # relee la serie: pudo cambiarse el aparato sin que haya habido un respaldo
    finally:
        lock.release()
    return push_commands(device_id, commands)


def execute_change_request(cr_id: int):
    with SessionLocal() as db:
        cr = db.get(ChangeRequest, cr_id)
        if cr.status not in ("approved",) or (cr.run_at is not None and cr.run_at > now()):
            return
        cr.status = "running"
        db.commit()
        if cr.kind == "firmware":
            from .firmware import execute_firmware_request
            return execute_firmware_request(db, cr)
        variables = json.loads(cr.variables or "{}")
        ids = json.loads(cr.device_ids)
        devices = list(db.scalars(select(Device).where(Device.id.in_(ids))))
        jobs = {}
        from . import units
        for dev in devices:
            try:
                blocked = units.change_block(db, cr, dev)
                if blocked:
                    jobs[dev.name] = UnitChanged(blocked)
                    continue
                cmds = render_commands(cr.body, dev, variables)
            except Exception as e:  # noqa: BLE001
                jobs[dev.name] = e
                continue
            jobs[dev.name] = (dev.id, pool.submit(_push_rollback if cr.is_rollback else push_commands, dev.id, cmds))
        report, ok, fail = [], 0, 0
        for name, job in jobs.items():
            if isinstance(job, Exception):
                fail += 1
                report.append(f"===== {name}: " + ("ERROR: " if isinstance(job, UnitChanged) else "ERROR de plantilla: ")
                              + str(job))
                continue
            dev_id, fut = job
            try:
                out = fut.result()
                ok += 1
                report.append(f"===== {name}: OK\n{out}")
                pool.submit(backup_device, dev_id, "push", cr.requested_by)
            except Exception as e:  # noqa: BLE001
                fail += 1
                report.append(f"===== {name}: ERROR\n{e}")
                # parte de los comandos pudo aplicarse: respaldar para que la versión refleje el estado real
                pool.submit(backup_device, dev_id, "push", cr.requested_by)
        cr.status = "done" if fail == 0 else ("failed" if ok == 0 else "partial")
        cr.result = "\n\n".join(report)
        cr.executed_at = now()
        db.commit()
        if cr.is_rollback:
            from . import kb
            kb.on_rollback_done(cr.id)  # «Falta documentar»: el cambio revertido
        sev = "info" if fail == 0 else "major"
        add_event(sev, "Solicitud de cambio ejecutada",
                  f"#{cr.id} '{cr.title}': {ok} OK, {fail} con error.")


def rollback_commands(device_id: int, version_id: int) -> tuple[list[str] | None, list[str]]:
    """(comandos, avisos) para volver a la versión; comandos None si la plataforma no se puede revertir por comandos."""
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        target = db.get(ConfigVersion, version_id)
        current = latest_version(db, device_id)
        if not target or not current:
            return [], []
        from . import units
        blocked = units.rollback_block(dev, target)
        if blocked:
            return None, [blocked]
        cmds, notes = rollback_plan(decrypt(current.content_enc), decrypt(target.content_enc),
                                    get_profile(dev.device_type), dev.host)
        if cmds is None:
            return None, notes
        return cmds, units.rollback_notes(current, target) + notes


# --------------------------------------------------------------------------- cumplimiento
def _policy_applies(policy: Policy, dev: Device) -> bool:
    if not policy.enabled:
        return False
    if policy.group_id and policy.group_id != dev.group_id:
        return False
    if policy.device_type_filter and not re.search(policy.device_type_filter, dev.device_type):
        return False
    return True


def run_compliance(device_id: int) -> tuple[int, int]:
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        ver = latest_version(db, device_id)
        if not dev or not ver:
            return 0, 0
        text = decrypt(ver.content_enc)
        db.execute(delete(ComplianceResult).where(ComplianceResult.device_id == device_id))
        passed = failed = 0
        new_failures = []
        for policy in db.scalars(select(Policy)):
            if not _policy_applies(policy, dev):
                continue
            for rule in policy.rules:
                try:
                    found = re.search(rule.pattern, text, re.MULTILINE) is not None
                except re.error:
                    found = False
                ok = found if rule.kind == "must_contain" else not found
                db.add(ComplianceResult(device_id=dev.id, policy_id=policy.id, rule_id=rule.id, passed=ok))
                if ok:
                    passed += 1
                else:
                    failed += 1
                    new_failures.append(f"[{rule.severity}] {policy.name} / {rule.name}")
        db.commit()
    if new_failures:
        add_event("major" if any("[critical]" in f for f in new_failures) else "warning",
                  "Infracción de cumplimiento", f"{dev.name}:\n" + "\n".join(new_failures), device_id,
                  notify=get_setting("notify_compliance", "1") == "1")
    if failed:  # corrección automática (si alguna política la tiene activada; nunca estropea la auditoría)
        from . import autofix
        autofix.kick()
    return passed, failed


# --------------------------------------------------------------------------- vulnerabilidades (NVD)
def _cpe_escape(v: str) -> str:
    return re.sub(r"([()\\!\"#$%&'*+,/:;<=>?@\[\]^`{|}~])", r"\\\1", v.lower())


KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
_kev_cache: tuple[float, frozenset] = (0.0, frozenset())


def _kev_file():
    from .config import DATA_DIR
    return DATA_DIR / "kev.json"


def refresh_kev(max_age: int = 86400) -> None:
    """Descarga (como mucho una vez al día) el catálogo KEV de CISA: CVE explotados activamente."""
    f = _kev_file()
    try:
        if f.exists() and time.time() - f.stat().st_mtime < max_age:
            return
        r = requests.get(KEV_URL, timeout=30)
        r.raise_for_status()
        ids = sorted({v["cveID"] for v in r.json().get("vulnerabilities", []) if v.get("cveID")})
        f.write_text(json.dumps(ids), encoding="utf-8")
    except Exception as e:  # noqa: BLE001 — sin conexión: se usa la copia anterior (o ninguna)
        log.info("No se pudo actualizar el catálogo KEV de CISA: %s", e)


def kev_ids() -> frozenset:
    """CVE del catálogo KEV guardado (vacío si nunca se pudo descargar)."""
    global _kev_cache
    f = _kev_file()
    try:
        mt = f.stat().st_mtime
    except OSError:
        return frozenset()
    if mt != _kev_cache[0]:
        try:
            _kev_cache = (mt, frozenset(json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            return frozenset()
    return _kev_cache[1]


NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
NVD_PAGE = 40      # CVE por petición. Los de equipos muy usados (Cisco IOS…) traen miles de CPE cada uno: una página de 200
                   # pesaba más de 1,5 MB, tardaba casi un minuto en NVD y la conexión solía cortarse a medias
NVD_MIN_PAGE = 5   # si una página se corta, se reintenta con la mitad de CVE hasta este mínimo
NVD_MAX = 2000     # tope de CVE por equipo
NVD_TRIES = 4      # intentos por página ante cortes, tiempos agotados, límite de peticiones (403/429) o errores 5xx
_nvd_sent: list[float] = []  # momentos de las últimas peticiones, para respetar el límite de NVD entre búsquedas
_nvd_lock = threading.Lock()


class NvdError(RuntimeError):
    def __init__(self, tries: int, last: str):
        super().__init__(f"NVD: {tries} intentos ({last})")
        self.tries, self.last = tries, last


_nvd_key_cache: tuple[float, str] = (0.0, "")


def nvd_api_key() -> str:
    """Clave de la API de NVD: la de opennccm.env (NCM_NVD_API_KEY) o, si no hay, la guardada en Ajustes (cifrada)."""
    global _nvd_key_cache
    if NVD_API_KEY:
        return NVD_API_KEY
    if time.time() - _nvd_key_cache[0] > 30:
        try:
            key = (get_setting("nvd_api_key", "") or "").strip()
        except Exception:  # noqa: BLE001 — sin base de datos se consulta igual, sin clave
            key = ""
        _nvd_key_cache = (time.time(), key)
    return _nvd_key_cache[1]


def _nvd_wait(sleep, clock):
    """Límite público de NVD: 5 peticiones cada 30 s sin clave, 50 con clave (ventana móvil)."""
    limit = 50 if nvd_api_key() else 5
    with _nvd_lock:
        now = clock()
        _nvd_sent[:] = [t for t in _nvd_sent if now - t < 30]
        if len(_nvd_sent) >= limit:
            sleep(30.5 - (now - _nvd_sent[0]))
            now = clock()
        _nvd_sent.append(now)


def nvd_query(params: dict, sleep=time.sleep, clock=time.monotonic) -> list[dict]:
    """Todos los CVE de una búsqueda en la API 2.0 de NVD, en páginas pequeñas y con reintentos por página.
    Si una página falla tras todos los intentos se lanza NvdError (y el resultado anterior del equipo se conserva)."""
    headers = {"apiKey": nvd_api_key()} if nvd_api_key() else {}
    out, start, total, size = [], 0, None, NVD_PAGE
    while total is None or start < min(total, NVD_MAX):
        last = ""
        for attempt in range(NVD_TRIES):
            if attempt:
                sleep(2 * attempt)
            _nvd_wait(sleep, clock)
            try:
                r = requests.get(NVD_URL, params={**params, "resultsPerPage": size, "startIndex": start},
                                 headers=headers, timeout=(10, 90))  # NVD a veces envía CVE grandes muy despacio
                if r.status_code in (403, 429) or r.status_code >= 500:
                    last = f"HTTP {r.status_code}"
                    continue
                r.raise_for_status()
                data = r.json()
                break
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
                    ValueError) as e:  # «Response ended prematurely», JSON cortado…
                last = str(e) or type(e).__name__
                size = max(NVD_MIN_PAGE, size // 2)  # respuesta demasiado grande: la próxima, más pequeña
        else:
            raise NvdError(NVD_TRIES, last)
        total = int(data.get("totalResults") or 0)
        page = data.get("vulnerabilities", [])
        out += page
        if not page:
            break
        start += len(page)
    return out


# Rangos reservados para documentación (RFC 5737): nunca son la dirección real de un servidor de la red
EXAMPLE_NET = re.compile(r"(?<![\d.])(192\.0\.2|198\.51\.100|203\.0\.113)\.(25[0-5]|2[0-4]\d|1?\d?\d)"
                         r"(?:/\d{1,2})?(?![\d.])")


# Comandos que apagan el acceso por el que OpenNCCM entra al equipo
TELNET_OFF = re.compile(r"(?im)^\s*(no\s+boot config flags telnetd|no ip telnet server|/ip service set telnet\b.*\bdisabled=yes"
                        r"|delete system services telnet\b|transport input ssh\s*$|undo telnet server)")
SSH_OFF = re.compile(r"(?im)^\s*(no ip ssh server|no ssh\s*$|/ip service set ssh\b.*\bdisabled=yes"
                     r"|delete system services ssh\s*$|undo stelnet server)")
ROOT_SSH_OFF = re.compile(r"(?im)^\s*set system services ssh root-login deny")


def lockout_risks(body: str, devices) -> list[str]:
    """Por qué aplicar estos comandos dejaría a OpenNCCM sin acceso a alguno de los equipos (vacío si no hay riesgo).
    Los equipos deben traer cargada su credencial."""
    from .i18n import _f
    out = []
    for d in devices:
        proto = (d.protocol or "ssh").lower()
        if proto == "telnet" and TELNET_OFF.search(body or ""):
            out.append(_f("OpenNCCM entra a {0} por Telnet: desactivarlo lo dejaría sin acceso. Cambie primero el equipo a SSH (Editar equipo) y vuelva a respaldarlo.", d.name))
        if proto == "ssh" and SSH_OFF.search(body or ""):
            out.append(_f("OpenNCCM entra a {0} por SSH: estos comandos lo desactivan y lo dejarían sin acceso.", d.name))
        user = (d.credential.username if getattr(d, "credential", None) else "") or ""
        if user.strip().lower() == "root" and ROOT_SSH_OFF.search(body or ""):
            out.append(_f("OpenNCCM entra a {0} con el usuario root: bloquear root por SSH lo dejaría sin acceso. Use primero una credencial con otro usuario.", d.name))
    return out


def example_addresses(text: str) -> list[str]:
    """Direcciones de ejemplo (192.0.2.x, 198.51.100.x, 203.0.113.x) que aparecen en unos comandos."""
    return sorted({m.group(0) for m in EXAMPLE_NET.finditer(text or "")})


def scan_cves(device_id: int) -> int:
    refresh_kev()
    with SessionLocal() as db:
        dev = db.get(Device, device_id)
        prof = get_profile(dev.device_type)
        if not dev.os_version:
            return -1
        items = []  # se consulta todo antes de borrar nada: si NVD falla se conserva el último resultado
        for params in nvd_searches(prof, dev.os_version, dev.model):
            items += nvd_query(params)
        db.execute(delete(Vulnerability).where(Vulnerability.device_id == device_id))
        count, seen = 0, set()
        for item in items:
            if item["cve"]["id"] in seen:  # NVD puede repetir un CVE entre páginas si se publica uno durante la consulta
                continue
            seen.add(item["cve"]["id"])
            cve = item["cve"]
            score = severity = None
            metrics = cve.get("metrics", {})
            for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
                if metrics.get(key):
                    m = metrics[key][0]
                    score = m["cvssData"].get("baseScore")
                    severity = m["cvssData"].get("baseSeverity") or m.get("baseSeverity")
                    break
            desc = next((d["value"] for d in cve.get("descriptions", []) if d["lang"] == "es"),
                        next((d["value"] for d in cve.get("descriptions", [])), ""))
            db.add(Vulnerability(device_id=device_id, cve_id=cve["id"], score=score, severity=severity,
                                 description=desc[:2000],
                                 url=f"https://nvd.nist.gov/vuln/detail/{cve['id']}"))
            count += 1
        db.commit()
        crit = db.scalars(select(Vulnerability).where(Vulnerability.device_id == device_id,
                                                      Vulnerability.severity == "CRITICAL")).all()
        if crit:
            msg = (f"{dev.name} ({dev.os_version}) tiene {len(crit)} CVE críticos: "
                   + ", ".join(v.cve_id for v in crit[:10]))
            # cada búsqueda (semanal, manual) no abre otra alarma igual: si la anterior sigue sin reconocer y dice lo
            # mismo, queda esa; si cambió la lista, se actualiza su texto sin volver a notificar
            open_ev = db.scalar(select(Event).where(Event.device_id == device_id, Event.category == "Vulnerabilidad de firmware",
                                                    Event.acknowledged.is_(False)).order_by(Event.id.desc()).limit(1))
            if open_ev is None:
                add_event("critical", "Vulnerabilidad de firmware", msg, device_id)
            elif open_ev.message != msg:
                open_ev.message = msg
                db.commit()
    _cve_mark_scanned(device_id)
    return count


def nvd_searches(prof, os_version: str, model: str | None = None) -> list[dict]:
    """Búsquedas en NVD para un perfil y una versión: una por CPE (algunos productos tienen varios nombres en NVD, y
    otros uno por modelo: Profile.cpe_model). Sin CPE se busca por texto (fabricante + versión)."""
    from .drivers import model_cpes
    cpes = ((prof.cpe,) if isinstance(prof.cpe, str) else tuple(prof.cpe or ())) + tuple(model_cpes(prof, model))
    if not cpes:
        return [{"keywordSearch": f"{prof.vendor} {os_version}"}]
    if prof.cpe_format == "junos" and (jv := junos_cpe_version(os_version)):
        return [{"virtualMatchString": f"{c}:{jv}"} for c in cpes]
    ver = os_version
    if prof.cpe_version and (m := re.search(prof.cpe_version, os_version)):
        ver = m.group(1)
    return [{"virtualMatchString": f"{c}:{_cpe_escape(ver)}"} for c in cpes]


def junos_cpe_version(v: str) -> str | None:
    """Versión de Junos como la registra NVD: versión y actualización en campos separados.
    «21.4R3-S5.4» → «21.4:r3-s5», «22.2R1.9» → «22.2:r1», «15.1X49-D200.3» → «15.1x49:d200»."""
    m = re.match(r"^(\d+\.\d+)(R\d+)(?:-(S\d+))?", v.strip(), re.I)
    if m:
        upd = m.group(2) + (f"-{m.group(3)}" if m.group(3) else "")
        return f"{_cpe_escape(m.group(1))}:{_cpe_escape(upd)}"
    m = re.match(r"^(\d+\.\d+X\d+)-(D\d+)", v.strip(), re.I)
    if m:
        return f"{_cpe_escape(m.group(1))}:{_cpe_escape(m.group(2))}"
    return None


# búsqueda de CVE de un equipo en segundo plano (NVD puede tardar minutos con equipos que tienen muchos CVE)
_cve_running: dict[int, float] = {}
_cve_last: dict[int, dict] = {}
_cve_lock = threading.Lock()


def _cve_mark_scanned(device_id: int):
    from .db import set_setting
    with _cve_lock:
        try:
            seen = json.loads(get_setting("cve_scanned", "{}") or "{}")
        except ValueError:
            seen = {}
        seen[str(device_id)] = now().isoformat()
        set_setting("cve_scanned", json.dumps(seen))


def cve_scanned_at(device_id: int):
    """Cuándo se consultó NVD por última vez para el equipo (también si no se encontró ningún CVE)."""
    from datetime import datetime
    try:
        v = json.loads(get_setting("cve_scanned", "{}") or "{}").get(str(device_id))
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def cve_scan_state(device_id: int) -> dict:
    """{"running": desde (epoch) o None, "last": {"ok", "n", "tries", "error", "at"} o None}."""
    return {"running": _cve_running.get(device_id), "last": _cve_last.get(device_id)}


def start_cve_scan(device_id: int) -> bool:
    """Lanza la búsqueda en segundo plano; False si ya hay una en curso para el equipo."""
    with _cve_lock:
        if device_id in _cve_running:
            return False
        _cve_running[device_id] = time.time()
    jobs.submit(_cve_job, device_id)
    return True


def _cve_job(device_id: int):
    res = {"ok": False, "n": None, "tries": None, "error": None, "at": time.time()}
    try:
        n = scan_cves(device_id)
        res.update(ok=n >= 0, n=n)
    except NvdError as e:
        res.update(tries=e.tries, error=e.last)
    except Exception as e:  # noqa: BLE001
        log.warning("CVE scan falló para %s: %s", device_id, e)
        res["error"] = str(e) or type(e).__name__
    finally:
        res["at"] = time.time()
        with _cve_lock:
            _cve_last[device_id] = res
            _cve_running.pop(device_id, None)


def scan_cves_many(ids: list[int]):
    for i in ids:  # nvd_query ya respeta el límite de peticiones de NVD
        try:
            scan_cves(i)
        except Exception as e:  # noqa: BLE001
            log.warning("CVE scan falló para %s: %s", i, e)


# --------------------------------------------------------------------------- resumen de un diff en palabras
_SUMMARY_SKIP = re.compile(r"^\s*(!|#|$)")


def _sections(text: str) -> dict[str, str]:
    """Línea -> sección (la línea sin sangría anterior), para decir «en interface Gi0/1: …»."""
    sec, out = "", {}
    for ln in text.replace("\r\n", "\n").split("\n"):
        if _SUMMARY_SKIP.match(ln):
            continue
        if not ln.startswith((" ", "\t")):
            sec = ln.strip()
            out.setdefault(ln.strip(), "")
        else:
            out.setdefault(ln.strip(), sec)
    return out


def diff_summary(old: str, new: str, limit: int = 5) -> list[str]:
    """Frases cortas que describen un cambio de configuración: qué se agregó, quitó o cambió y dónde.
    Reglas simples: dos líneas de la misma sección que empiezan igual (mismas 2 primeras palabras) son un cambio."""
    from .i18n import _f
    so, sn = _sections(old), _sections(new)
    removed = [ln for ln in so if ln not in sn]
    added = [ln for ln in sn if ln not in so]
    key = lambda ln: " ".join(ln.split()[:2]).lower()  # noqa: E731
    phrases, used_add = [], set()
    for r in removed:
        match = next((a for a in added if a not in used_add and key(a) == key(r) and sn[a] == so[r]), None)
        if not match and so[r]:  # dentro de un bloque basta con la primera palabra («description», «shutdown»…)
            match = next((a for a in added if a not in used_add and sn[a] == so[r]
                          and a.split()[:1] == r.split()[:1]), None)
        where = so[r]
        if match:
            used_add.add(match)
            phrases.append(_f("en «{0}»: «{1}» → «{2}»", where, r, match) if where else _f("«{0}» → «{1}»", r, match))
        else:
            phrases.append(_f("en «{0}» se quitó «{1}»", where, r) if where else _f("se quitó «{0}»", r))
    # bloques nuevos: una sola frase por sección nueva
    new_secs = {}
    for a in added:
        if a in used_add:
            continue
        if sn[a] and sn[a] in added:
            new_secs.setdefault(sn[a], []).append(a)
            continue
        if not sn[a] and a in {x for x in sn.values()}:
            new_secs.setdefault(a, [])
            continue
        phrases.append(_f("en «{0}» se agregó «{1}»", sn[a], a) if sn[a] else _f("se agregó «{0}»", a))
    for sec, lines in new_secs.items():
        phrases.append(_f("se agregó «{0}» ({1} líneas)", sec, len(lines) + 1) if lines else _f("se agregó «{0}»", sec))
    more = len(phrases) - limit
    out = phrases[:limit]
    if more > 0:
        out.append(_f("y {0} cambios más", more))
    return out


def test_rule(text: str, pattern: str, kind: str) -> dict:
    """Prueba una regla de cumplimiento contra un texto de configuración (editor de políticas)."""
    try:
        rx = re.compile(pattern, re.MULTILINE)
    except re.error as e:
        return {"error": str(e)}
    lines = []
    for m in rx.finditer(text):  # la línea completa donde coincide, no solo el trozo
        start = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.start())
        line = text[start:end if end >= 0 else len(text)].strip()[:160]
        if line and line not in lines:
            lines.append(line)
        if len(lines) == 5:
            break
    found = rx.search(text) is not None
    return {"found": found, "passed": found if kind == "must_contain" else not found, "lines": lines}

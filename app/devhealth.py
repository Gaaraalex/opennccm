"""Salud del equipo, leída en la misma conexión del respaldo: tiempo encendido (para ver reinicios), uso de CPU, disco o
flash y temperatura. Las fuentes y los ventiladores ya los lee app/chassis.py (parte de atrás de la ficha); aquí se
avisa cuando una pasa a fallar.

Cada fabricante da estos datos con su orden. Mucho ya viene en el inventario del respaldo (MikroTik «/system resource
print»: uptime, cpu-load y disco; Cisco y Huawei «show/display version»: «uptime is…»; EXOS «show switch»: «System
UpTime»; FastPath «show sysinfo»: «System Up Time») y la temperatura de MikroTik y de Juniper sale de las órdenes de la
parte de atrás. Para lo que falta, COMMANDS da órdenes de solo lectura por perfil.

Avisos (alarmas de la campana, una vez por cambio y no en cada respaldo):
- reinicio: el tiempo encendido es menor que el de la lectura anterior más el tiempo que pasó. Si en el mismo respaldo
  cambió la versión de firmware, es por la actualización (info); si no, un aviso.
- disco o flash por encima del límite (Ajustes › Alertas, 90 % de fábrica; mayor desde el 97 %).
- temperatura por encima del límite (80 °C de fábrica).
- una fuente o un ventilador que pasa a fallar (mayor).
El uso de CPU se muestra pero no avisa: una sola muestra cada respaldo no dice si el equipo está cargado de verdad.
"""
from __future__ import annotations

import re
import time
from datetime import datetime

from .drivers import FASTPATH, HUAWEI, get_profile
from .i18n import _f

MARK = "### salud: "
_LINUX = {"linux", "ubuntu_server", "alpine_linux", "cumulus_linux", "opengear_linux"}
_BSD = {"pfsense", "opnsense"}
_PROC_UPTIME = {"ubiquiti_airos", "ubiquiti_airfiber", "ubiquiti_unifi_ap", "ubiquiti_edgerouter", "vyos", "ubiquiti_usg"}

COMMANDS = {
    "cisco_ios": ["show processes cpu | include CPU utilization", "dir | include bytes total"],
    "cisco_xe": ["show processes cpu | include CPU utilization", "dir | include bytes total"],
    "cisco_nxos": ["show system resources"],
    "juniper_junos": ["show system uptime", "show chassis routing-engine", "show system storage"],
    "extreme_exos": ["show temperature"],
    "fortinet": ["get system performance status"],
}


def commands(device_type: str) -> list[str]:
    if device_type in COMMANDS:
        return COMMANDS[device_type]
    if device_type in _LINUX:
        return ["cat /proc/uptime", "df -P /", "cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null"]
    if device_type in _BSD:
        return ["sysctl -n kern.boottime", "df -P /"]
    if device_type in _PROC_UPTIME:
        return ["cat /proc/uptime"]
    fam = get_profile(device_type).family
    if fam == HUAWEI:
        return ["display cpu-usage", "dir"]
    if fam == FASTPATH:
        return ["show process cpu"]
    return []


def read(conn, device_type: str) -> str | None:
    """Salidas de las órdenes de salud. Nunca hace fallar el respaldo."""
    out = []
    for c in commands(device_type):
        try:
            out.append(MARK + c + "\n" + conn.send_command(c, read_timeout=30))
        except Exception:  # noqa: BLE001
            continue
    return "\n".join(out) or None


# ---------------------------------------------------------------- lectura
_UNIT = {"y": 365 * 86400, "w": 7 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}
_TOK = re.compile(r"(\d+)\s*(?:\(s\))?\s*(years?|yrs?|y|weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)"
                  r"(?![a-z])", re.I)
_HMS = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])")


def duration(text: str) -> int | None:
    """«2 weeks, 3 days, 4 hours, 5 minutes», «1w2d03:04:05», «3 days 4 hrs 5 mins», «3 day(s), 04:05:06»… -> segundos."""
    total, found = 0, False
    for n, unit in _TOK.findall(text or ""):
        u = unit.lower()
        k = "m" if u.startswith("min") else "y" if u.startswith("y") else "w" if u.startswith("w") else u[0]
        total += int(n) * _UNIT[k]
        found = True
    hms = _HMS.search(text or "")
    if hms:
        total += int(hms.group(1)) * 3600 + int(hms.group(2)) * 60 + int(hms.group(3) or 0)
        found = True
    return total if found else None


def _section(raw: str, cmd: str) -> str:
    """La salida de una orden de read() dentro del texto guardado."""
    i = raw.find(MARK + cmd + "\n")
    if i < 0:
        return ""
    rest = raw[i + len(MARK) + len(cmd) + 1:]
    j = rest.find(MARK)
    return rest if j < 0 else rest[:j]


def uptime(inv: str, raw: str, chassis_raw: str = "") -> int | None:
    t = (inv or "") + "\n" + (raw or "")
    s = _section(raw or "", "cat /proc/uptime").strip()
    m = re.match(r"(\d+)(?:\.\d+)?\s", s + " ")
    if m and s:
        return int(m.group(1))
    s = _section(raw or "", "sysctl -n kern.boottime")
    m = re.search(r"sec\s*=\s*(\d{9,})", s)
    if m:
        return max(0, int(time.time()) - int(m.group(1)))
    m = re.search(r"(?i)system booted:.*\(([^)]*?)\s*ago\)", t)  # Junos
    if m:
        return duration(m.group(1))
    for rx in (r"(?im)^\s*uptime:\s*(\S.*)$",  # MikroTik
               r"(?i)\buptime\s+is\s+([^\n]+)",  # Cisco, Huawei, NX-OS («Kernel uptime is…»)
               r"(?i)system\s*up\s*time[.:\s]*([^\n]+)",  # EXOS, FastPath
               r"(?i)sys\s*up\s*time\s*:\s*([^\n]+)",  # VOSS
               r"(?im)^\s*uptime\s+(\d[^\n]+)$",  # Junos «show chassis routing-engine»
               r"(?i)\buptime:\s*([^\n]+)"):  # FortiGate
        m = re.search(rx, t)
        if m:
            d = duration(m.group(1))
            if d is not None:
                return d
    return None


def cpu(inv: str, raw: str) -> int | None:
    t = (inv or "") + "\n" + (raw or "")
    m = re.search(r"(?i)cpu-load:\s*(\d+)\s*%", t)  # MikroTik
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)five minutes:\s*(\d+)\s*%", t)  # Cisco IOS
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)CPU Usage\s*:\s*(\d+)\s*%", t)  # Huawei
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)Total CPU Utilization\s+([\d.]+)\s*%", t)  # FastPath
    if m:
        return round(float(m.group(1)))
    m = re.search(r"(?i)(?:\bidle\s+(\d+(?:\.\d+)?)\s*percent|(\d+(?:\.\d+)?)\s*%\s*idle)", t)  # Junos, FortiGate, NX-OS
    if m:
        return max(0, min(100, round(100 - float(m.group(1) or m.group(2)))))
    return None


_SIZE = {"": 1, "B": 1, "BYTES": 1, "K": 1024, "KB": 1024, "KIB": 1024, "M": 1024 ** 2, "MB": 1024 ** 2, "MIB": 1024 ** 2,
         "G": 1024 ** 3, "GB": 1024 ** 3, "GIB": 1024 ** 3, "T": 1024 ** 4, "TB": 1024 ** 4, "TIB": 1024 ** 4}


def _bytes(n: str, unit: str) -> float:
    return float(n.replace(",", "")) * _SIZE.get(unit.upper(), 1)


_JUNOS_MOUNTS = {"/", "/.mount", "/var", "/.mount/var", "/config", "/.mount/config", "/var/log", "/.mount/var/log",
                 "/.mount/tmp", "/tmp"}


def disk(inv: str, raw: str) -> dict | None:
    """{"pct": % usado, "free": bytes, "total": bytes} del disco o la flash principal."""
    t = (inv or "") + "\n" + (raw or "")
    f = re.search(r"(?i)free-hdd-space:\s*([\d.]+)\s*([KMGT]i?B)", t)  # MikroTik
    tot = re.search(r"(?i)total-hdd-space:\s*([\d.]+)\s*([KMGT]i?B)", t)
    if f and tot:
        free, total = _bytes(*f.groups()), _bytes(*tot.groups())
    else:
        m = re.search(r"(?i)([\d,]+)\s*(bytes|KB|MB)\s+total(?:\s+available)?\s*\(\s*([\d,]+)\s*(bytes|KB|MB)\s+free\)", t)
        if m:  # Cisco «dir», Huawei «dir»
            total, free = _bytes(m.group(1), m.group(2)), _bytes(m.group(3), m.group(4))
        else:
            best = None
            for line in (_section(raw or "", "df -P /") + "\n" + _section(raw or "", "show system storage")).splitlines():
                p = line.split()
                if len(p) >= 6 and re.fullmatch(r"\d+%", p[-2]):
                    mount = p[-1]
                    if mount != "/" and mount not in _JUNOS_MOUNTS:
                        continue
                    pct = int(p[-2][:-1])
                    if best is None or pct > best["pct"]:
                        best = {"pct": pct, "free": None, "total": None}
                        try:  # df -P: bloques de 1024
                            if p[1].isdigit() and p[3].isdigit():
                                best["total"], best["free"] = int(p[1]) * 1024, int(p[3]) * 1024
                        except (ValueError, IndexError):
                            pass
            return best
    if not total:
        return None
    return {"pct": round(100 * (total - free) / total), "free": int(free), "total": int(total)}


_TEMP_SKIP = re.compile(r"(?i)threshold|limit|shutdown|alert|alarm|warning level|critical level|\bmax|\bmin\b|hysteresis")


def temperature(inv: str, raw: str, chassis_raw: str = "") -> float | None:
    """La mayor temperatura que informa el equipo, en °C."""
    vals = [float(n) for n in re.findall(r"(?im)\s(-?\d+(?:\.\d+)?)\s+(?:normal|warning|critical|alarm)\b",
                                          _section(raw or "", "show temperature"))]  # EXOS: una fila por unidad
    t = "\n".join(x for x in (inv, raw, chassis_raw) if x)
    for line in t.splitlines():
        if not re.search(r"(?i)temp", line) and not re.search(r"(?i)degrees?\s*c|°\s*c|celsius", line):
            continue
        if _TEMP_SKIP.search(line) and not re.search(r"(?i)\b(normal|ok)\b\s*-?\d", line):
            continue
        m = re.search(r"(?i)([\d.]+)\s+(?:normal|warning|critical|alarm)\b", line)  # EXOS «show temperature»
        if m:
            vals.append(float(m.group(1)))
            continue
        for n in re.findall(r"(?i)(-?\d+(?:\.\d+)?)\s*(?:°\s*C|degrees?\s*C(?:elsius)?|C\b|celsius)", line):
            vals.append(float(n))
        m = re.match(r"(?i)\s*\d*\s*(?:cpu-|board-|sfp-|switch-|phy-)?temperature\d*\s*:?\s+(\d+(?:\.\d+)?)\s*(?:C)?\s*$", line)
        if m:  # MikroTik: «temperature: 45C» / «  1 cpu-temperature  52  C»
            vals.append(float(m.group(1)))
    for n in re.findall(r"(?m)^\s*(\d{4,6})\s*$", _section(raw or "", "cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null")):
        vals.append(int(n) / 1000)  # Linux: milésimas de grado
    vals = [v for v in vals if -40 < v < 150]
    return max(vals) if vals else None


def parse(inventory: str | None, raw: str | None, chassis_raw: str | None = None) -> dict | None:
    inv, raw, ch = inventory or "", raw or "", chassis_raw or ""
    h = {"up": uptime(inv, raw, ch), "cpu": cpu(inv, raw), "disk": disk(inv, raw), "temp": temperature(inv, raw, ch)}
    return h if any(v is not None for v in h.values()) else None


# ---------------------------------------------------------------- avisos
def human(secs: int) -> str:
    d, rem = divmod(int(secs), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return _f("{0} d {1} h", d, h)
    if h:
        return _f("{0} h {1} min", h, m)
    return _f("{0} min", m)


def size(n: int | None) -> str:
    if n is None:
        return "—"
    for u in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TiB"


def alerts(name: str, prev: dict | None, cur: dict | None, at: datetime, fw_changed: bool, prev_rear: dict | None,
           rear: dict | None, disk_pct: int = 90, temp_c: float = 80) -> list[tuple[str, str]]:
    """[(severidad, mensaje)] de lo que cambió entre la lectura anterior y esta."""
    out = []
    prev, cur = prev or {}, cur or {}
    up, pup = cur.get("up"), prev.get("up")
    if up is not None and pup is not None and prev.get("at"):
        try:
            elapsed = (at - datetime.fromisoformat(prev["at"])).total_seconds()
        except (TypeError, ValueError):
            elapsed = None
        if elapsed is not None and elapsed >= 0 and up + 300 < pup + elapsed:
            if fw_changed:
                out.append(("info", _f("{0} se reinició al cambiar de firmware (encendido hace {1}).", name, human(up))))
            else:
                out.append(("warning", _f("{0} se reinició (encendido hace {1}) y no fue por una actualización de firmware.",
                                          name, human(up))))
    dk, pdk = cur.get("disk"), prev.get("disk")
    if dk and dk.get("pct") is not None and dk["pct"] >= disk_pct and not (pdk and (pdk.get("pct") or 0) >= disk_pct):
        sev = "major" if dk["pct"] >= 97 else "warning"
        if dk.get("total"):
            out.append((sev, _f("{0}: disco al {1} % ({2} libres de {3}).", name, dk["pct"], size(dk.get("free")),
                                size(dk["total"]))))
        else:
            out.append((sev, _f("{0}: disco al {1} %.", name, dk["pct"])))
    tc, ptc = cur.get("temp"), prev.get("temp")
    if tc is not None and tc >= temp_c and not (ptc is not None and ptc >= temp_c):
        out.append(("warning", _f("{0}: temperatura de {1} °C (el límite es {2} °C).", name, round(tc), round(temp_c))))
    for kind in ("psu", "fan"):
        before = {x.get("n"): x.get("s") for x in (prev_rear or {}).get(kind, [])}
        for x in (rear or {}).get(kind, []):
            if x.get("s") == "fail" and before.get(x.get("n")) != "fail":
                why = (x.get("st") or "").strip()[:60] or "fail"
                out.append(("major", _f("{0}: la fuente {1} falla ({2}).", name, x.get("n"), why) if kind == "psu" else
                            _f("{0}: el ventilador {1} falla ({2}).", name, x.get("n"), why)))
    return out


def view(dev) -> dict | None:
    """Lo que muestra la tarjeta «Salud» de la ficha: encendido, CPU, disco, temperatura, fuentes y ventiladores."""
    import json
    try:
        h = json.loads(dev.health) if dev.health else {}
    except ValueError:
        h = {}
    try:
        rear = (json.loads(dev.ports) or {}).get("rear") or {} if dev.ports else {}
    except (ValueError, AttributeError):
        rear = {}
    psu, fan = rear.get("psu") or [], rear.get("fan") or []
    if not h and not psu and not fan:
        return None
    out = {"at": None, "up": None, "boot": None, "cpu": h.get("cpu"), "disk": h.get("disk"), "temp": h.get("temp"),
           "psu": psu, "fan": fan, "psu_bad": [x for x in psu if x.get("s") == "fail"],
           "fan_bad": [x for x in fan if x.get("s") == "fail"]}
    try:
        at = datetime.fromisoformat(h["at"]) if h.get("at") else None
    except ValueError:
        at = None
    out["at"] = at
    if h.get("up") is not None:
        out["up"] = human(h["up"])
        if at is not None:
            from datetime import timedelta
            out["boot"] = at - timedelta(seconds=h["up"])
    if out["disk"]:
        out["disk"] = dict(out["disk"], free_h=size(out["disk"].get("free")), total_h=size(out["disk"].get("total")))
    return out

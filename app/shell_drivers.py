"""Drivers de Netmiko propios para sistemas basados en un shell Unix que Netmiko no trae.

- pfSense y OPNsense: al entrar por SSH como admin/root muestran un menú de consola numerado
  («Enter an option:»). Se elige «8) Shell», se cambia a /bin/sh y se fija un prompt conocido, porque el
  prompt de tcsh/csh de estos sistemas («[2.7.2-RELEASE][admin@pfSense]/root: ») no termina en $ ni #.
  Un usuario con shell propio (sin menú) entra igual: se salta el paso del menú.
- Alpine Linux: el shell es ash (BusyBox); sirve el driver de Linux tal cual.
- Ubuntu Server / Debian: bash; también el driver de Linux.
- Cambium cnPilot E-series: CLI propia; solo acepta «\\r» como Enter.

app.drivers llama a register() para que Netmiko los reconozca como cualquier otro device_type.
"""
from __future__ import annotations

import re
import time

from netmiko.ssh_dispatcher import CLASS_MAPPER, platforms
from netmiko.linux.linux_ssh import LinuxSSH
from netmiko.exceptions import ReadTimeout
from netmiko.mikrotik.mikrotik_ssh import MikrotikRouterOsSSH
from netmiko.terminal_server.terminal_server import TerminalServerSSH

PROMPT = "ncm# "
MENU = re.compile(r"Enter an option:\s*$")
SHELL = re.compile(r"[#$%>:]\s*$")
# secuencias OSC de la terminal; Ubuntu 26.04 (systemd 257+) manda «ESC ]3008;start=<uuid>;...» con un
# identificador nuevo en cada orden, que haría ver un cambio en cada respaldo
OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")


class FreeBSDFirewallSSH(LinuxSSH):
    """pfSense / OPNsense."""

    def _read_until(self, pattern: re.Pattern, timeout: float, quiet: float = 1.0) -> str:
        """Lee hasta ver el patrón al final y que el equipo deje de mandar texto (quiet segundos): el aviso de entrada
        de OPNsense 26.7 llega en trozos y uno puede terminar en «->» («LAN (vtnet0)    -> v4: …»), que parecía un
        prompt; se mandaba «exec /bin/sh» al menú y el respaldo fallaba con «Pattern not detected»."""
        out, end, last = "", time.time() + timeout, time.time()
        while time.time() < end:
            got = self.read_channel()
            if got:
                out += got
                last = time.time()
            elif pattern.search(out) and time.time() - last >= quiet:
                return out
            time.sleep(0.2)
        return out

    def session_preparation(self) -> None:
        self.ansi_escape_codes = True
        first = self._read_until(re.compile(r"(Enter an option:|[#$%>:])\s*$"), 25)
        if MENU.search(first):
            self.write_channel("8" + self.RETURN)          # 8) Shell
            self._read_until(SHELL, 15)
        # sh con un prompt fijo; se escribe partido para que el eco del comando no parezca el prompt
        self.write_channel("exec /bin/sh" + self.RETURN)
        time.sleep(0.5)
        self.write_channel("PS1='ncm''# '; export PS1; unset HISTFILE" + self.RETURN)
        self._read_until(re.compile(re.escape(PROMPT.strip()) + r"\s*$"), 15)
        self.clear_buffer()
        self.set_base_prompt()


class UbuntuServerSSH(LinuxSSH):
    """Ubuntu Server / Debian: la orden de respaldo es larga y la terminal la parte en varias líneas, así que Netmiko
    no reconoce su eco. Cada orden va entre dos marcas que solo salen así en la salida real (en el eco van partidas
    por comillas) y se toma lo que queda entre ellas."""

    BEGIN, END = "NCM-INICIO", "NCM-FIN"

    def send_command(self, command_string, *args, **kwargs):
        wrapped = f'echo {self.BEGIN[:7]}""{self.BEGIN[7:]}; {command_string}; echo {self.END[:6]}""{self.END[6:]}'
        kwargs.update(cmd_verify=False, strip_command=False, strip_prompt=True,
                      expect_string=rf"{self.END}\r?\n[^\n]*[#$]\s*$")
        out = super().send_command(wrapped, *args, **kwargs)
        out = OSC.sub("", out)
        lines = [line.rstrip() for line in out.replace("\r\n", "\n").replace("\r", "").split("\n")]
        if self.BEGIN in lines and self.END in lines:
            start = len(lines) - 1 - lines[::-1].index(self.BEGIN)
            lines = lines[start + 1:lines.index(self.END, start)]
        return "\n".join(lines)


class RouterOSSSH(MikrotikRouterOsSSH):
    """MikroTik RouterOS. Desde RouterOS 7.25, al entrar pregunta al terminal su tamaño (ESC[6n) y no muestra nada más
    hasta recibir una tecla, aunque el usuario lleve «+t» (sin detección de terminal): Netmiko esperaba el prompt y
    agotaba el tiempo. Un Enter lo desbloquea; en versiones anteriores solo añade un prompt vacío."""

    def special_login_handler(self, delay_factor: float = 1.0) -> None:
        """Como el de Netmiko (licencia, aviso sin licencia, configuración por defecto, contraseña nueva) más la
        pregunta del tamaño del terminal de RouterOS 7.25, que se contesta con un Enter."""
        notices = {'Please press "Enter" to continue!': self.RETURN, "Do you want to see the software license": "n",
                   'remove this default configuration type "r"': self.RETURN, "new password>": "\x03",
                   "\x1b[6n": "\x1b[4098;511R"}
        pattern = "(?:" + "|".join([self.prompt_pattern] + [re.escape(k) for k in notices]) + ")"
        for _ in range(15):
            try:
                data = self.read_until_pattern(pattern=pattern, re_flags=re.I, read_timeout=5)
            except ReadTimeout:
                # RouterOS 7.25 pregunta la posición del cursor (ESC[6n) para medir el terminal y no sigue hasta
                # recibirla: se contesta 4098 filas × 511 columnas (sin respuesta usa 80 columnas y parte las líneas
                # largas de /export) y un Enter por si no esperaba nada
                self.write_channel("\x1b[4098;511R")
                time.sleep(0.5)
                self.write_channel(self.RETURN)
                continue
            for text, answer in notices.items():
                if text.lower() in data.lower():
                    self.write_channel(answer)
                    break
            else:
                if re.search(self.prompt_pattern, data, re.I):
                    return
        raise ValueError("Unexpected output in special_login_handler")


ZWSP = "​"


class CambiumCnPilotSSH(TerminalServerSSH):
    """Cambium cnPilot E-series (e400/e410/e500/e600…). Solo acepta «\\r» como Enter: con «\\n» (el de Netmiko) responde
    líneas vacías y no vuelve a mostrar el prompt, así que no se encontraba el prompt y «show config» salía vacío. Además
    mete un U+200B (espacio de ancho cero) en las líneas en blanco de la salida, que se quita."""

    def __init__(self, *args, **kwargs):
        if kwargs.get("default_enter") is None:
            kwargs["default_enter"] = "\r"
        super().__init__(*args, **kwargs)

    def session_preparation(self) -> None:
        self._test_channel_read(pattern=r"[>#]")
        self.set_base_prompt()

    def send_command(self, *args, **kwargs):
        out = super().send_command(*args, **kwargs)
        return out.replace(ZWSP, "") if isinstance(out, str) else out

    def send_command_timing(self, *args, **kwargs):
        out = super().send_command_timing(*args, **kwargs)
        return out.replace(ZWSP, "") if isinstance(out, str) else out


DRIVERS = {"pfsense": FreeBSDFirewallSSH,
           "cambium_cnpilot": CambiumCnPilotSSH, "opnsense": FreeBSDFirewallSSH, "alpine_linux": LinuxSSH,
           "ubuntu_server": UbuntuServerSSH,
           # Ubiquiti: airOS, airFiber y AP UniFi son BusyBox (prompt «XW.v6.3.11#»); el USG es EdgeOS
           "ubiquiti_airos": LinuxSSH, "ubiquiti_airfiber": LinuxSSH, "ubiquiti_unifi_ap": LinuxSSH,
           "ubiquiti_usg": CLASS_MAPPER["ubiquiti_edgerouter"],
           # OLT ZTE ZXA10 (C300/C320 y TITAN C600/C620…): la misma CLI que ZXROS (prompt «ZXAN#», «terminal length 0»,
           # «write» para guardar), por SSH o Telnet
           "zte_olt": CLASS_MAPPER["zte_zxros"], "zte_olt_telnet": CLASS_MAPPER["zte_zxros_telnet"],
           "zte_olt_titan": CLASS_MAPPER["zte_zxros"], "zte_olt_titan_telnet": CLASS_MAPPER["zte_zxros_telnet"]}


# sustituyen al driver de Netmiko para ese device_type
OVERRIDES = {"mikrotik_routeros": RouterOSSSH, "mikrotik_routeros_ssh": RouterOSSSH}


def register() -> None:
    for key, cls in DRIVERS.items():
        if key not in CLASS_MAPPER:
            CLASS_MAPPER[key] = cls
            platforms.append(key)  # ConnectHandler valida device_type contra esta lista
    CLASS_MAPPER.update(OVERRIDES)

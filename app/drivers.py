"""Perfiles de fabricantes.

Cada perfil indica a Netmiko qué driver usar y qué comandos ejecutar para
respaldar, inventariar y aplicar cambios. Para añadir un fabricante nuevo basta
con agregar un Profile a la lista PROFILES (cualquier device_type soportado por
Netmiko: https://github.com/ktbyers/netmiko/blob/develop/PLATFORMS.md).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Familias de sintaxis (se usan para generar comandos de reversión)
IOS = "ios"        # jerárquico con indentación, negación con "no "
HUAWEI = "huawei"  # jerárquico, negación con "undo "
SET = "set"        # líneas "set ..." / "delete ..." (Junos set, VyOS)
MERGE = "merge"    # sin reversión inteligente: se re-aplica la configuración completa
FASTPATH = "fastpath"  # Broadcom FastPath (Ubiquiti EdgeSwitch): bloques cerrados con «exit», sin sangría


@dataclass
class Profile:
    key: str                      # device_type de Netmiko
    label: str
    vendor: str
    backup: str                   # comando para obtener la configuración en ejecución
    startup: str | None = None    # comando para la configuración de arranque (detección de conflictos)
    inventory: str | None = "show version"  # varios comandos: uno por línea (se juntan las salidas)
    family: str = IOS
    commit: bool = False          # requiere commit tras cambios (Junos, PAN-OS, VyOS...)
    save: bool = True             # ejecutar save_config() tras aplicar cambios
    telnet: bool = False          # (obsoleto: el soporte Telnet se detecta en Netmiko en tiempo de ejecución)
    note: str | None = None       # advertencia mostrada al usuario (p. ej. comando a verificar)
    firmware: dict | None = None  # {"fs":..., "boot":[config], "exec":[exec], "reload":cmd} para actualizar firmware
    ignore: list[str] = field(default_factory=list)  # regex de líneas volátiles a descartar
    cpe: str | tuple[str, ...] | None = None  # prefijo(s) CPE para buscar CVE en NVD
    cpe_version: str | None = None  # regex que extrae de la versión del equipo la que usa NVD (p. ej. sin n.º de compilación)
    cpe_format: str | None = None   # "junos": NVD separa versión y actualización («21.4R3-S5.4» → «21.4:r3-s5»)
    cve_note: tuple[str, str] | None = None  # (clave, enlace): aviso en Vulnerabilidades si el fabricante publica sus CVE fuera de NVD
    version_re: list[str] = field(default_factory=list)
    model_re: list[str] = field(default_factory=list)
    serial_re: list[str] = field(default_factory=list)
    # licencia del equipo (WatchGuard: feature key): se lee y se guarda UNA vez, en el primer respaldo que la consigue
    license_cmd: str | None = None
    license_label: str = "Licencia"
    # si el comando solo trae un resumen: expresión que saca de él los ID y se pide «license_cmd ID» por cada uno.
    # Una licencia guardada sin el detalle (versiones anteriores) se vuelve a leer una vez.
    license_ids: str | None = None
    license_mark: str | None = None
    backup_timeout: int = 180  # segundos para leer la configuración (una OLT con miles de ONU tarda más)
    # NVD registra algunos productos por modelo («cisco:sg350-28_firmware»): (expresión sobre el modelo del equipo,
    # plantilla del CPE con {0} = lo que captura la expresión, en minúsculas)
    cpe_model: list[tuple[str, str]] = field(default_factory=list)
    # comando de inventario que depende de lo que respondieron los anteriores: (expresión sobre esa salida, plantilla
    # con {0} = lo que captura). La OLT ZTE da la serie en el detalle de su tarjeta de control, cuya ranura cambia.
    inventory_more: tuple[str, str] | None = None

    @property
    def inventory_label(self) -> str:
        """Comandos de inventario en una línea («show version + show switch»)."""
        return (self.inventory or "").replace("\n", " + ")


CISCO_IGNORE = [
    r"^! (Last configuration change|NVRAM config last updated|No configuration change since)",
    r"^Building configuration",
    r"^Current configuration\s*:",
    r"^ntp clock-period",
    r"^!Time:",
    r"^!Running configuration last done at",
    r"^Cryptochecksum:",
]

# Broadcom FastPath (EdgeSwitch, UniFi Switch): líneas del encabezado que cambian en cada lectura
FASTPATH_IGNORE = [r"^!\s*System Up Time", r"^!\s*Current SNTP Synchronized Time", r"^!\s*Current Configuration:",
                   r"^!\s*Config Created Time"]
# «show version» de FastPath usa relleno con puntos («Serial Number....... X»); parse_inventory lo convierte a «:»
FASTPATH_VERSION = [r"Software Version\s*:\s*(\S+)"]
FASTPATH_MODEL = [r"Machine Model\s*:\s*(.+)", r"Machine Type\s*:\s*(.+)"]
FASTPATH_SERIAL = [r"Serial Number\s*:\s*(\S+)"]
SEMVER3 = r"^v?(\d+\.\d+\.\d+)"  # «1.9.3.5263085» o «v2.0.9-hotfix.7» → «1.9.3», «2.0.9», como las publica NVD
VOSS_CVE_NOTE = ("extreme", "https://www.extremenetworks.com/support/security-advisories")  # (aviso, enlace)
ZTE_OLT_CVE_NOTE = ("zte", "https://www.zte.com.cn/global/cybersecurity/ztepsirt/security-bulletins")
HUAWEI_CVE_NOTE = ("huawei", "https://www.huawei.com/en/psirt/all-bulletins")

PROFILES: list[Profile] = [
    # ---------------- Cisco ----------------
    Profile("cisco_ios", "Cisco IOS", "Cisco", "show running-config", "show startup-config",
            telnet=True, ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:ios",
            version_re=[r"Version ([\w.()]+)"], model_re=[r"[Cc]isco (\S+) .*(?:processor|bytes of memory)"],
            serial_re=[r"Processor board ID (\S+)", r"System serial number\s*:\s*(\S+)"]),
    Profile("cisco_xe", "Cisco IOS-XE", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:ios_xe",
            version_re=[r"Cisco IOS XE Software, Version (\S+)", r"Version ([\w.()]+)"],
            model_re=[r"[Cc]isco (\S+) .*(?:processor|bytes of memory)"],
            serial_re=[r"Processor board ID (\S+)", r"System serial number\s*:\s*(\S+)"]),
    Profile("cisco_nxos", "Cisco NX-OS", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:nx-os",
            version_re=[r"NXOS: version (\S+)", r"system:\s+version (\S+)"],
            model_re=[r"cisco (Nexus\S*\s*\S+)"], serial_re=[r"Processor Board ID (\S+)"]),
    Profile("cisco_xr", "Cisco IOS-XR", "Cisco", "show running-config", None, commit=True, save=False,
            telnet=True, ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:ios_xr",
            version_re=[r"Version ([\w.]+)"], model_re=[r"cisco (\S+) .*processor"]),
    Profile("cisco_asa", "Cisco ASA / Firepower (ASA)", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:adaptive_security_appliance_software",
            version_re=[r"Software Version (\S+)"], model_re=[r"Hardware:\s+(\S+?),"],
            serial_re=[r"Serial Number: (\S+)"]),
    Profile("cisco_ftd", "Cisco Firepower Threat Defense", "Cisco", "show running-config", None,
            save=False, family=MERGE, ignore=CISCO_IGNORE,
            version_re=[r"Version (\S+)"], serial_re=[r"Serial Number: (\S+)"]),
    Profile("cisco_wlc", "Cisco WLC (AireOS)", "Cisco", "show run-config commands", None,
            inventory="show sysinfo", family=MERGE,
            version_re=[r"Product Version\.+ (\S+)"], model_re=[r"Product Name\.+ (.+)"],
            serial_re=[r"Serial Number\.+ (\S+)"]),
    Profile("cisco_s300", "Cisco Small Business (SG300/350/550)", "Cisco", "show running-config",
            "show startup-config", ignore=CISCO_IGNORE,
            version_re=[r"SW version\s+(\S+)", r"Version:\s*(\S+)"]),
    # ---------------- Juniper ----------------
    Profile("juniper_junos", "Juniper Junos (formato set)", "Juniper",
            "show configuration | display set | no-more", None, family=SET, commit=True, save=False,
            telnet=True, ignore=[r"^## Last commit", r"^## Last changed"], cpe="cpe:2.3:o:juniper:junos",
            cpe_format="junos",
            # «show version» no trae la serie: está en la línea Chassis de «show chassis hardware», antes de la
            # descripción («Chassis   [REV 07  750-021778]  JN11E3A6EAFA   MX80»); sin serie (vMX: «Chassis  VMX») no se toma
            inventory="show version\nshow chassis hardware",
            version_re=[r"Junos: (\S+)", r"JUNOS .*\[(\S+)\]"], model_re=[r"Model: (\S+)"],
            serial_re=[r"(?m)^Chassis[ \t]+(?:REV[ \t]+\S+[ \t]+)?(?:\d{3}-\d{6}[ \t]+)?(\S+)[ \t]+\S"]),
    # ---------------- Arista ----------------
    Profile("arista_eos", "Arista EOS", "Arista", "show running-config", "show startup-config",
            telnet=True, ignore=[r"^! Command:", r"^! Startup-config last modified", r"^! device:"],
            cpe="cpe:2.3:o:arista:eos",
            version_re=[r"Software image version: (\S+)"], model_re=[r"^Arista (\S+)"],
            serial_re=[r"Serial number:\s+(\S+)"]),
    # ---------------- HPE / Aruba ----------------
    Profile("hp_procurve", "HPE ProCurve / Aruba OS-Switch", "HPE", "show running-config",
            "show config", inventory="show system", telnet=True,
            ignore=[r"^Running configuration:", r"^; .* Configuration Editor; Created on release"],
            version_re=[r"Software revision\s*:\s*(\S+)"], serial_re=[r"Serial Number\s*:\s*(\S+)"]),
    Profile("hp_comware", "HPE Comware / H3C", "HPE", "display current-configuration",
            "display saved-configuration", inventory="display version", family=HUAWEI, telnet=True,
            version_re=[r"Version (\S+),"], model_re=[r"(?:HPE|H3C) (\S+) uptime"]),
    Profile("aruba_aoscx", "Aruba AOS-CX", "HPE Aruba", "show running-config", "show startup-config",
            ignore=[r"^Current configuration:", r"^!Version ArubaOS-CX", r"^!export-password"],
            cpe="cpe:2.3:o:arubanetworks:arubaos-cx", cpe_version=r"(\d+\.\d+\.\d+)",  # «FL.10.10.1000» → NVD «10.10.1000»
            version_re=[r"Version\s*:\s*(\S+)"], serial_re=[r"Serial Number\s*:\s*(\S+)"]),
    # ArubaOS: controladoras y Mobility Access Switch (S2500, S3500…). «show version» trae «ArubaOS (MODEL: ArubaS2500-48P),
    # Version 7.4.0.7»; la serie sale de «show inventory» («System Serial#» o, en controladoras, «SC Serial#»)
    Profile("aruba_os", "Aruba Controller (ArubaOS)", "HPE Aruba", "show running-config", None,
            inventory="show version\nshow inventory",
            version_re=[r"Version (\d+\.\d+\.\d+\.\d+)", r"Version (\S+)"],
            model_re=[r"MODEL:\s*(?:Aruba)?([\w-]+)\)", r"System Model#?\s*:\s*(\S+)", r"SC Model#\s*:\s*(\S+)"],
            serial_re=[r"System Serial#\s*:\s*(\w+)", r"SC Serial#\s*:\s*(\w+)", r"Serial#?\s*:\s*(\w+)"]),
    # ---------------- Huawei ----------------
    Profile("huawei", "Huawei VRP", "Huawei", "display current-configuration", "display saved-configuration",
            inventory="display version", family=HUAWEI, telnet=True,
            ignore=[r"^!Software Version", r"^!Last configuration was", r"^!Last configuration was saved"],
            version_re=[r"VRP \(R\) software, Version (\S+ \([^)]+\))", r"Version (\S+)"],
            model_re=[r"HUAWEI (\S+) (?:uptime|Routing Switch)"], cve_note=HUAWEI_CVE_NOTE),
    Profile("huawei_vrpv8", "Huawei VRP v8 (CE/NE)", "Huawei", "display current-configuration", None,
            inventory="display version", family=HUAWEI, commit=True,
            ignore=[r"^!Software Version", r"^!Last configuration was"], version_re=[r"Version (\S+)"],
            cve_note=HUAWEI_CVE_NOTE),
    # ---------------- Firewalls ----------------
    Profile("fortinet", "Fortinet FortiGate (FortiOS)", "Fortinet", "show", None,
            inventory="get system status", family=MERGE, save=False,
            ignore=[r"^#conf_file_ver=", r"^#config-version=", r"^#buildno=", r"^#global_vdom="],
            cpe="cpe:2.3:o:fortinet:fortios",
            version_re=[r"Version: \S+ v([\d.]+)"], model_re=[r"Version: (\S+) v"],
            serial_re=[r"Serial-Number: (\S+)"]),
    Profile("paloalto_panos", "Palo Alto PAN-OS", "Palo Alto", "show config running", None,
            inventory="show system info", family=MERGE, commit=True, save=False,
            cpe="cpe:2.3:o:paloaltonetworks:pan-os",
            version_re=[r"sw-version: (\S+)"], model_re=[r"model: (\S+)"], serial_re=[r"serial: (\S+)"]),
    Profile("checkpoint_gaia", "Check Point Gaia", "Check Point", "show configuration", None,
            inventory="show version all", family=MERGE, save=True,
            ignore=[r"^# Exported by", r"^# Language version"],
            version_re=[r"Product version Check Point Gaia (\S+)"]),
    Profile("sophos_sfos", "Sophos XG / SFOS", "Sophos", "show", None, inventory=None, family=MERGE,
            save=False),
    Profile("f5_tmsh", "F5 BIG-IP (tmsh)", "F5", "list one-line", None, inventory="show sys version",
            family=MERGE, save=False, version_re=[r"Version\s+(\S+)"]),
    # ---------------- Otros switches/routers ----------------
    Profile("mikrotik_routeros", "MikroTik RouterOS", "MikroTik", "/export terse", None,
            inventory="/system resource print\n/system routerboard print", family=MERGE, save=False, firmware={"method": "routeros"},
            ignore=[r"^# \w{3}/\d{2}/\d{4} \d", r"^# \d{4}-\d{2}-\d{2} \d", r"^# software id"],
            cpe="cpe:2.3:o:mikrotik:routeros",
            version_re=[r"version: ([\d.]+)"], model_re=[r"board-name: (.+)"], serial_re=[r"serial-number: (\S+)"]),
    # SwitchOS no tiene SSH: el respaldo se descarga por HTTP (app/swos.py); el comando del perfil no se usa
    Profile("mikrotik_swos", "MikroTik SwitchOS (SwOS / SwOS Lite)", "MikroTik", "backup.swb (HTTP)", None,
            inventory=None, family=MERGE, save=False,
            version_re=[r"Version: (\S+)"], model_re=[r"Model: (.+)"], serial_re=[r"Serial: (\S+)"],
            note="SwitchOS se gestiona por HTTP (puerto 80): OpenNCCM descarga el mismo respaldo (backup.swb) que su "
                 "interfaz web. No admite cambios por comandos ni consola SSH. Para restaurar una versión: "
                 "SwitchOS › System (o Upgrade) › Restore Backup, con el archivo descargado de OpenNCCM."),
    Profile("dell_os10", "Dell EMC OS10", "Dell", "show running-configuration", "show startup-configuration",
            ignore=[r"^! Version"], version_re=[r"OS Version: (\S+)"], serial_re=[r"Service Tag: (\S+)"]),
    Profile("dell_force10", "Dell Force10 / FTOS", "Dell", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, version_re=[r"Software Version:\s*(\S+)"]),
    Profile("dell_powerconnect", "Dell PowerConnect / N-Series", "Dell", "show running-config",
            "show startup-config", ignore=CISCO_IGNORE, version_re=[r"Version\s+(\S+)"]),
    Profile("extreme_exos", "Extreme EXOS", "Extreme", "show configuration", None,
            telnet=True, family=MERGE,
            ignore=[r"^# Module devmgr configuration", r"^#\s*$", r"^# .*Configuration generated"],
            # «show version» trae la serie («Switch : <n.º de parte> <serie> Rev ...») pero no el modelo,
            # que sale de «System Type» en «show switch»
            inventory="show version\nshow switch",
            version_re=[r"Image\s*:\s*ExtremeXOS version (\S+)"],
            model_re=[r"System Type:\s*(\S.*?)\s*$"],
            serial_re=[r"^Switch\s*:\s*\S+\s+(\S+)\s+Rev"]),
    # VOSS no tiene «show version»: el modelo, la serie y la versión salen de «show sys-info»
    Profile("extreme_vsp", "Extreme VSP (VOSS)", "Extreme", "show running-config", None,
            inventory="show sys-info", ignore=CISCO_IGNORE,
            cpe="cpe:2.3:a:avaya:vsp_operating_system_software", cve_note=VOSS_CVE_NOTE,  # VOSS era «Avaya VSP OS»
            version_re=[r"SysDescr\s*:.*?\((\d[\w.\-]*)\)", r"Software Version\s*:\s*(\S+)"],
            model_re=[r"ModelName\s*:\s*(\S+)", r"BoxType\s*:\s*(\S+)", r"^\s*Chassis\s*:\s*(\S+)"],
            serial_re=[r"Serial#\s*:\s*(\S+)", r"Serial Number\s*:\s*(\S+)"]),
    Profile("ruckus_fastiron", "Ruckus/Brocade ICX FastIron", "Ruckus", "show running-config",
            "show configuration", telnet=True, ignore=CISCO_IGNORE,
            version_re=[r"SW: Version (\S+)"], serial_re=[r"Serial\s+#:\s*(\S+)"]),
    Profile("nokia_sros", "Nokia SR OS", "Nokia", "admin display-config", None, family=MERGE,
            ignore=[r"^# Generated", r"^# Finished"], version_re=[r"TiMOS-\S+-(\S+)"]),
    Profile("alcatel_aos", "Alcatel-Lucent OmniSwitch", "Alcatel-Lucent", "show configuration snapshot",
            None, inventory="show system", family=MERGE, ignore=[r"^! File:"]),
    Profile("vyos", "VyOS", "VyOS", "show configuration commands", None, family=SET, commit=True,
            save=True, version_re=[r"Version:\s+VyOS (\S+)"]),
    Profile("ubiquiti_edgerouter", "Ubiquiti EdgeRouter", "Ubiquiti", "show configuration commands", None,
            family=SET, commit=True, firmware={"method": "edgeos"}, version_re=[r"Version:\s+v(\S+)"],
            cpe=("cpe:2.3:o:ui:edgeos", "cpe:2.3:o:ui:edgemax_edgerouter_firmware"), cpe_version=SEMVER3),
    Profile("ubiquiti_edgeswitch", "Ubiquiti EdgeSwitch", "Ubiquiti", "show running-config", None,
            family=FASTPATH, ignore=CISCO_IGNORE + FASTPATH_IGNORE,
            version_re=FASTPATH_VERSION + [r"Firmware Version\s*:\s*(\S+)"],
            model_re=FASTPATH_MODEL, serial_re=FASTPATH_SERIAL,
            cpe=("cpe:2.3:o:ui:edgeswitch_firmware", "cpe:2.3:o:ubnt:edgeswitch_firmware"), cpe_version=SEMVER3),
    # airOS (airMAX M con airOS 6, airMAX AC con airOS 8), airFiber y los AP UniFi son Linux (BusyBox) y guardan toda
    # su configuración en /tmp/system.cfg (líneas «clave=valor»). La versión y el modelo salen de /etc/version y
    # /etc/board.info (airOS) o de la orden «info» (UniFi).
    Profile("ubiquiti_airos", "Ubiquiti airMAX M / AC (airOS)", "Ubiquiti", "cat /tmp/system.cfg", None,
            inventory="cat /etc/version; cat /etc/board.info", family=MERGE, save=False, firmware={"method": "airos"},
            version_re=[r"^[A-Z0-9]+\.v(\d+\.\d+\.\d+)"], model_re=[r"^board\.name=(.+?)\s*$"],
            serial_re=[r"^board\.hwaddr=([0-9A-Fa-f]{12})\s*$"],  # Ubiquiti usa la MAC como número de serie
            cpe=("cpe:2.3:o:ui:airos", "cpe:2.3:o:ubnt:airos", "cpe:2.3:o:ui:airmax_ac_firmware",
                 "cpe:2.3:o:ui:airmax_m_firmware", "cpe:2.3:o:ui:airmax_m_xw_firmware", "cpe:2.3:o:ui:airmax_m_xm_firmware",
                 "cpe:2.3:o:ui:airmax_m_ti_firmware"), cpe_version=SEMVER3,
            note="airMAX M (M2, M5: NanoStation, Rocket, NanoBeam, PowerBeam, LiteBeam M con airOS 6) y airMAX AC "
                 "(airOS 8). Para restaurar una versión: airOS › System › Configuration Management › Upload "
                 "Configuration, con el «system.cfg» que descarga OpenNCCM."),
    Profile("ubiquiti_airfiber", "Ubiquiti airFiber (AF5XHD, AF60, AF24HD, AF5X)", "Ubiquiti", "cat /tmp/system.cfg",
            None, inventory="cat /etc/version; cat /etc/board.info", family=MERGE, save=False, firmware={"method": "airos"},
            version_re=[r"^[A-Z0-9]+\.v(\d+\.\d+\.\d+)"], model_re=[r"^board\.name=(.+?)\s*$"],
            serial_re=[r"^board\.hwaddr=([0-9A-Fa-f]{12})\s*$"],  # Ubiquiti usa la MAC como número de serie
            cpe=("cpe:2.3:o:ui:af5x_firmware", "cpe:2.3:o:ui:af5_firmware", "cpe:2.3:o:ui:airfiber_af60_firmware",
                 "cpe:2.3:o:ui:airfiber_af60-xg_firmware", "cpe:2.3:o:ui:airfiber_af24hd_firmware",
                 "cpe:2.3:o:ui:airfiber_af24_firmware"), cpe_version=SEMVER3,
            note="Comando tomado de la documentación del fabricante, sin verificar en hardware. Los airFiber antiguos "
                 "(AF24, AF5 sin X) tienen otra interfaz de comandos: use un comando de respaldo personalizado."),
    Profile("ubiquiti_unifi_ap", "Ubiquiti UniFi AP", "Ubiquiti", "cat /tmp/system.cfg", None,
            inventory="info\ncat /etc/board.info", family=MERGE, save=False,
            version_re=[r"Version:\s+v?(\S+)"], model_re=[r"Model:\s+(.+?)\s*$", r"^board\.name=(.+?)\s*$"],
            serial_re=[r"^board\.hwaddr=([0-9A-Fa-f]{12})\s*$"],
            cpe=("cpe:2.3:o:ui:unifi_uap_firmware", "cpe:2.3:o:ui:unifi_ap_ac_lite_firmware",
                 "cpe:2.3:o:ui:unifi_meshing_access_point_firmware"), cpe_version=SEMVER3,
            note="Los AP UniFi los configura el controlador UniFi Network: OpenNCCM guarda y compara su configuración, "
                 "pero los cambios y su reversión se hacen en UniFi Network."),
    Profile("ubiquiti_usg", "Ubiquiti UniFi Security Gateway (USG)", "Ubiquiti", "show configuration commands", None,
            family=SET, commit=True, version_re=[r"Version:\s+v(\S+)"], model_re=[r"HW model:\s+(.+?)\s*$"],
            cve_note=("ubiquiti", "https://community.ui.com/releases"),
            note="El USG lo configura el controlador UniFi Network (config.gateway.json): OpenNCCM guarda y compara su "
                 "configuración, pero los cambios y su reversión se hacen en UniFi Network."),
    Profile("tplink_jetstream", "TP-Link JetStream", "TP-Link", "show running-config", "show startup-config",
            inventory="show system-info", ignore=CISCO_IGNORE),
    # ---------------- ZTE ----------------
    # Switches y routers ZXR10 (2900E, 5900E, 5960, 8900E, 9900, M6000…): «show version» trae
    # «ZXR10 5960-56TM-HC Software, Version: V3.02.20…» o «ZXR10_5952 Software, Version ZXR10 5900 V2.8.23…»
    Profile("zte_zxros", "ZTE ZXR10 (switches y routers ZXROS)", "ZTE", "show running-config", None, telnet=True,
            ignore=CISCO_IGNORE,
            version_re=[r"Software,\s*Version:?\s*(?:ZXR10\s+\S+\s+)?(V[\w.\-]+)", r"ROS Version\s+(V[\w.\-]+)"],
            model_re=[r"(?m)^(ZXR10[ _][\w\-]+)\s+Software"], serial_re=[r"System serial\s*:\s*(\S+)"]),
    # NVD casi no tiene CPE de las OLT ZXA10 (de la C320 ninguno, consultado en 2026-11): ZTE publica sus avisos en su web
    # OLT GPON/EPON ZXA10 de la serie C300 (C300, C320, C350, C220): el prompt es «ZXAN#». «show system-group» trae
    # «System Description: C320 Version V2.1.0 Software» y «show card» las tarjetas con su versión. La configuración
    # incluye cada ONU (interface gpon-onu_1/2/3:18, pon-onu-mng…): con miles de ONU tarda en leerse.
    Profile("zte_olt", "ZTE ZXA10 OLT (C300, C320, C350, C220)", "ZTE", "show running-config", None,
            inventory="show system-group\nshow card", telnet=True, ignore=CISCO_IGNORE, backup_timeout=900,
            version_re=[r"System Description:\s*(?:ZXA10\s+)?C\d{3}\w*\s+Version\s+(V[\w.\-]+)"],
            model_re=[r"System Description:\s*(?:ZXA10\s+)?(C\d{3}\w*)"], cve_note=ZTE_OLT_CVE_NOTE,
            # la serie está en «show card slotno N» de la tarjeta de control (SMXA/SCXN…: ranura 3-4 en la C320,
            # 10-11 en la C300): se busca en «show card» y se pide su detalle («Serial-Number : 713547900809»)
            inventory_more=(r"(?m)^\s*\d+\s+\d+\s+(\d+)\s+(?:SMX|SCX|SCT|SMT)\w*\s", "show card slotno {0}"),
            serial_re=[r"Serial-Number\s*:\s*(\w+)"]),
    # OLT ZXA10 TITAN (C600, C610, C620, C650, C680): la misma CLI de OLT; la versión sale de «show software»
    Profile("zte_olt_titan", "ZTE ZXA10 OLT TITAN (C600, C610, C620, C650, C680)", "ZTE", "show running-config", None,
            inventory="show software\nshow card", telnet=True, ignore=CISCO_IGNORE, backup_timeout=900,
            version_re=[r"Software,?\s*Version\s*:?\s*(V[\w.\-]+)", r"Version\s*:\s*(V[\w.\-]+)"],
            model_re=[r"\b(C6[0-9]{2})\b"], cve_note=ZTE_OLT_CVE_NOTE),
    Profile("ruijie_os", "Ruijie OS", "Ruijie", "show running-config", None, telnet=True, ignore=CISCO_IGNORE),
    Profile("allied_telesis_awplus", "Allied Telesis AlliedWare Plus", "Allied Telesis",
            "show running-config", "show startup-config", ignore=CISCO_IGNORE),
    Profile("zyxel_os", "Zyxel", "Zyxel", "show running-config", None, family=MERGE),
    Profile("linux", "Linux (iptables/servidor)", "Linux", "cat /etc/network/interfaces; iptables-save",
            None, inventory="uname -a", family=MERGE, save=False, ignore=[r"^# (Generated|Completed) .* on "]),
    # Cortafuegos FreeBSD: toda la configuración está en un XML (el mismo que exporta la web en Diagnóstico →
    # Copia de seguridad). Driver propio en app/shell_drivers.py: atraviesa el menú de consola («8) Shell»).
    Profile("pfsense", "pfSense", "Netgate", "cat /cf/conf/config.xml", None,
            inventory='echo "Version: $(cat /etc/version)"; echo "Model: $(kenv -q smbios.system.product)"; '
                      'echo "Serial: $(kenv -q smbios.system.serial)"',
            family=MERGE, save=False, cpe="cpe:2.3:a:netgate:pfsense",
            version_re=[r"^Version: (\S+)"], model_re=[r"^Model: (\S.*?)\s*$"], serial_re=[r"^Serial: (\S+)"],
            note="Use el usuario admin (o uno con acceso al shell): el archivo de configuración solo lo lee root. "
                 "Los cambios y la reversión se hacen desde la web de pfSense; OpenNCCM respalda y compara."),
    Profile("opnsense", "OPNsense", "Deciso", "cat /conf/config.xml", None,
            inventory='echo "Version: $(opnsense-version -v)"; echo "Model: $(kenv -q smbios.system.product)"; '
                      'echo "Serial: $(kenv -q smbios.system.serial)"',
            family=MERGE, save=False, cpe="cpe:2.3:a:opnsense:opnsense",
            version_re=[r"^Version: (\S+)"], model_re=[r"^Model: (\S.*?)\s*$"], serial_re=[r"^Serial: (\S+)"],
            note="Use root (o un usuario con shell y permiso de lectura de /conf/config.xml). Los cambios y la "
                 "reversión se hacen desde la web de OPNsense; OpenNCCM respalda y compara."),
    # Ubuntu Server (26.04 LTS y anteriores) y Debian: solo configuración en texto, nunca secretos (/etc/shadow, claves
    # privadas, certificados) ni datos. En 26.04: chrony (sources.d) y sudo-rs, que lee los mismos sudoers.
    Profile("ubuntu_server", "Ubuntu Server / Debian", "Linux", 'S=; sudo -n true 2>/dev/null && S="sudo -n"; for f in /etc/hostname /etc/hosts /etc/systemd/resolved.conf /etc/network/interfaces /etc/netplan/*.yaml /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf /etc/passwd /etc/group /etc/sudoers /etc/sudoers.d/* /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources /etc/apt/apt.conf.d/20auto-upgrades /etc/crontab /etc/cron.d/* /etc/chrony/chrony.conf /etc/chrony/sources.d/* /etc/chrony/conf.d/* /etc/systemd/timesyncd.conf /etc/ufw/ufw.conf /etc/ufw/user.rules /etc/ufw/user6.rules; do [ -f "$f" ] && { echo "### $f"; $S cat "$f" 2>/dev/null | sed -E \'s/((password|psk)"?[[:space:]]*:[[:space:]]*).*/\\1***/\'; }; done; echo "### hora"; timedatectl show -p Timezone -p NTP 2>/dev/null; echo "### ufw"; $S ufw status verbose 2>/dev/null; echo "### iptables"; $S iptables-save 2>/dev/null | sed -E \'s/\\[[0-9]+:[0-9]+\\]$/[0:0]/\'; echo "### nftables"; $S nft -s list ruleset 2>/dev/null; echo "### paquetes instalados a mano"; apt-mark showmanual 2>/dev/null; echo "### servicios activados"; systemctl list-unit-files --state=enabled --no-legend --no-pager 2>/dev/null | awk \'{print $1}\'; echo "### crontab de root"; $S crontab -l -u root 2>/dev/null; true',
            None, inventory='cat /etc/os-release 2>/dev/null; echo "Model: $(cat /sys/class/dmi/id/product_name 2>/dev/null)"; echo "Serial: $(sudo -n cat /sys/class/dmi/id/product_serial 2>/dev/null)"', family=MERGE, save=False,
            version_re=[r'^VERSION="([\d.]+(?: LTS)?)', r'^VERSION_ID="([^"]+)"'],
            model_re=[r"^Model: (\S.*?)\s*$"], serial_re=[r"^Serial: (\S+)"],
            note="Respalda red (netplan o interfaces), DNS, SSH, cuentas y sudo, repositorios, paquetes instalados a "
                 "mano, servicios, cron, hora y cortafuegos (ufw, iptables, nftables). Nunca contraseñas, claves "
                 "privadas ni datos. Algunos archivos y el cortafuegos solo se leen con sudo sin contraseña."),
    Profile("alpine_linux", "Alpine Linux", "Linux",
            "for f in /etc/hostname /etc/hosts /etc/resolv.conf /etc/network/interfaces /etc/apk/world "
            "/etc/apk/repositories /etc/ssh/sshd_config; do [ -f $f ] && echo \"### $f\" && cat $f; done; "
            "rc-update show 2>/dev/null | sed 's/^/### servicio: /'; iptables-save 2>/dev/null; "
            "nft list ruleset 2>/dev/null",
            None, inventory='echo "Version: $(cat /etc/alpine-release)"; '
                            'echo "Model: $(cat /sys/class/dmi/id/product_name 2>/dev/null)"; '
                            'echo "Serial: $(cat /sys/class/dmi/id/product_serial 2>/dev/null)"',
            family=MERGE, save=False, ignore=[r"^# (Generated|Completed) .* on "],
            version_re=[r"^Version: (\S+)"], model_re=[r"^Model: (\S.*?)\s*$"], serial_re=[r"^Serial: (\S+)"],
            note="Respalda red, DNS, paquetes (apk world), servicios, SSH y cortafuegos. Con un usuario sin root "
                 "el número de serie y las reglas del cortafuegos pueden quedar vacíos."),
]

VERIFY = ("Comando tomado de la documentación del fabricante, sin verificar en hardware. Si el respaldo "
          "falla, defina un 'comando de respaldo personalizado' en el dispositivo.")

# Fabricantes adicionales soportados por Netmiko 4.x
PROFILES += [
    # Cisco (variantes)
    Profile("cisco_s200", "Cisco Small Business SG200", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("cisco_s500", "Cisco Small Business SG500/550X", "Cisco", "show running-config",
            "show startup-config", ignore=CISCO_IGNORE),
    Profile("cisco_ioswlc", "Cisco Catalyst 9800 WLC", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, cpe="cpe:2.3:o:cisco:ios_xe",
            version_re=[r"Cisco IOS XE Software, Version (\S+)"], serial_re=[r"Processor board ID (\S+)"]),
    Profile("cisco_ap", "Cisco Aironet AP (autónomo)", "Cisco", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("cisco_viptela", "Cisco SD-WAN vEdge (Viptela)", "Cisco", "show running-config", None,
            family=MERGE, commit=True, save=False, note=VERIFY),
    # Aruba / HPE / H3C alias
    Profile("aruba_osswitch", "Aruba OS-Switch (ProCurve)", "HPE Aruba", "show running-config", "show config",
            inventory="show system",
            ignore=[r"^Running configuration:", r"^; .* Configuration Editor; Created on release"],
            version_re=[r"Software revision\s*:\s*(\S+)"], serial_re=[r"Serial Number\s*:\s*(\S+)"]),
    Profile("h3c_comware", "H3C Comware", "H3C", "display current-configuration", "display saved-configuration",
            inventory="display version", family=HUAWEI, version_re=[r"Version (\S+),"]),
    # Huawei acceso/óptico
    Profile("huawei_olt", "Huawei OLT (MA5600/MA5800)", "Huawei", "display current-configuration", None,
            inventory="display version", family=MERGE, note=VERIFY),
    Profile("huawei_smartax", "Huawei SmartAX", "Huawei", "display current-configuration", None,
            inventory="display version", family=MERGE, note=VERIFY),
    # Brocade / Extreme / Avaya / Nortel / Enterasys
    Profile("brocade_netiron", "Brocade/Extreme NetIron", "Brocade", "show running-config", "show configuration",
            ignore=CISCO_IGNORE),
    Profile("brocade_nos", "Brocade VDX (NOS)", "Brocade", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("brocade_fos", "Brocade Fibre Channel (FOS)", "Brocade", "configshow", None, inventory="version",
            family=MERGE, save=False, version_re=[r"Fabric OS:\s+v(\S+)"]),
    Profile("extreme_ers", "Extreme/Avaya/Nortel ERS (BayStack)", "Extreme", "show running-config", None,
            inventory="show sys-info", ignore=CISCO_IGNORE, version_re=[r"SW:v(\S+)"],
            model_re=[r"(?:Ethernet Routing Switch|Ethernet Switch) (\S+)"]),
    Profile("extreme_slx", "Extreme SLX", "Extreme", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("extreme_nos", "Extreme NOS (VDX)", "Extreme", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("extreme_wing", "Extreme WiNG (Motorola/Zebra)", "Extreme", "show running-config", None,
            ignore=CISCO_IGNORE),
    Profile("extreme", "Extreme ExtremeWare (Summit/Alpine/BlackDiamond)", "Extreme", "show configuration",
            None, family=MERGE),
    Profile("enterasys", "Extreme Enterasys (SecureStack/Matrix)", "Extreme", "show config", None,
            family=MERGE, note=VERIFY),
    # Balanceadores / ADC
    Profile("a10", "A10 Networks Thunder/AX", "A10 Networks", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE, version_re=[r"version (\S+),"]),
    Profile("netscaler", "Citrix ADC / NetScaler", "Citrix", "show ns runningConfig", None,
            inventory="show ns version", family=MERGE, version_re=[r"NetScaler NS(\S+)"]),
    # Proveedores de servicio / óptico
    Profile("adtran_os", "Adtran NetVanta / AOS", "Adtran", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("adva_fsp150f2", "ADVA FSP150CC (F2)", "ADVA", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("adva_fsp150f3", "ADVA FSP150CC (F3)", "ADVA", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("ciena_saos", "Ciena SAOS 6/8", "Ciena", "configuration show", None, inventory="chassis show",
            family=MERGE),
    Profile("ciena_saos10", "Ciena SAOS 10", "Ciena", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("calix_b6", "Calix B6", "Calix", "show running-config", None, family=MERGE, note=VERIFY),
    Profile("calix_exa", "Calix E-Series (EXA)", "Calix", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("ericsson_ipos", "Ericsson IPOS (Redback/SmartEdge)", "Ericsson", "show configuration", None,
            family=MERGE, commit=True, save=False),
    Profile("ericsson_mltn63", "Ericsson MINI-LINK 6352/63xx", "Ericsson", "show running-config", None,
            family=MERGE, note=VERIFY),
    Profile("ericsson_mltn66", "Ericsson MINI-LINK 6600", "Ericsson", "show running-config", None,
            family=MERGE, note=VERIFY),
    Profile("ipinfusion_ocnos", "IP Infusion OcNOS", "IP Infusion", "show running-config", None,
            commit=True, ignore=CISCO_IGNORE),
    Profile("infinera_packet", "Infinera (Packet)", "Infinera", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("coriant", "Coriant 8600", "Coriant", "show running-config", None, family=MERGE, note=VERIFY),
    Profile("nokia_srl", "Nokia SR Linux", "Nokia", "info flat", None, family=MERGE, commit=True,
            save=False, note=VERIFY),
    Profile("nokia_isam", "Nokia ISAM (OLT)", "Nokia", "info configure flat", None, family=MERGE,
            note=VERIFY),
    Profile("raisecom_roap", "Raisecom (ROAP)", "Raisecom", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("raisecom_ros", "Raisecom (ROS)", "Raisecom", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("casa_cmts", "Casa Systems CMTS", "Casa", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("arris_cer", "Arris/CommScope E6000 CER", "Arris", "show running-config", None,
            ignore=CISCO_IGNORE, note=VERIFY),
    # Switches de campus/datacenter de otros fabricantes
    Profile("dell_os6", "Dell EMC N-Series (OS6)", "Dell", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("dell_os9", "Dell EMC S/Z-Series (OS9)", "Dell", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("dell_sonic", "Dell Enterprise SONiC", "Dell", "show running-configuration", None, family=MERGE),
    Profile("edgecore_sonic", "Edge-Core SONiC", "Edge-Core", "show runningconfiguration all", None,
            family=MERGE, save=False),
    Profile("cumulus_linux", "NVIDIA Cumulus Linux 5.x (NVUE)", "NVIDIA", "nv config show -o commands", None,
            family=MERGE, save=False, inventory="nv show system"),
    Profile("mellanox_mlnxos", "NVIDIA/Mellanox Onyx (MLNX-OS)", "NVIDIA", "show running-config", None,
            ignore=[r"^## Running database", r"^## Generated at", r"^##$"], family=MERGE),
    Profile("dlink_ds", "D-Link DES/DGS/DXS", "D-Link", "show config current_config", None,
            inventory="show switch", family=MERGE),
    Profile("netgear_prosafe", "Netgear ProSafe / M-Series", "Netgear", "show running-config", None,
            ignore=CISCO_IGNORE),
    Profile("fiberstore_fsos", "FS (FSOS)", "FS", "show running-config", "show startup-config",
            ignore=CISCO_IGNORE),
    Profile("fiberstore_fsosv2", "FS (FSOS v2)", "FS", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("fiberstore_networkos", "FS (NetworkOS)", "FS", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("hirschmann_hios", "Belden Hirschmann HiOS", "Hirschmann", "show running-config-script", None,
            family=MERGE),
    Profile("moxa_nos", "Moxa", "Moxa", "show running-config", None, ignore=CISCO_IGNORE, note=VERIFY),
    Profile("lancom_lcossx4", "LANCOM LCOS SX 4", "LANCOM", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("lancom_lcossx5", "LANCOM LCOS SX 5", "LANCOM", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("maipu", "Maipu", "Maipu", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("alaxala_ax26s", "Alaxala AX26S", "Alaxala", "show running-config", None, family=MERGE),
    Profile("alaxala_ax36s", "Alaxala AX36S/AX3600", "Alaxala", "show running-config", None, family=MERGE),
    Profile("apresia_aeos", "Hitachi Cable Apresia", "Hitachi", "show running-config", None, family=MERGE,
            note=VERIFY),
    Profile("nec_ix", "NEC UNIVERGE IX", "NEC", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("yamaha", "Yamaha RTX", "Yamaha", "show config", None, inventory="show environment",
            family=MERGE),
    Profile("iij_seilos", "IIJ SEIL", "IIJ", "show config", None, family=MERGE, note=VERIFY),
    Profile("furukawa_fitelnet", "Furukawa FITELnet", "Furukawa", "show running-config", None,
            ignore=CISCO_IGNORE, note=VERIFY),
    Profile("fujitsu_sir", "Fujitsu Si-R", "Fujitsu", "show candidate-config", None, family=MERGE,
            note=VERIFY),
    Profile("centec_os", "Centec", "Centec", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("broadcom_icos", "Broadcom ICOS (white box)", "Broadcom", "show running-config", None,
            ignore=CISCO_IGNORE),
    Profile("quanta_mesh", "Quanta", "Quanta", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("supermicro_smis", "Supermicro", "Supermicro", "show running-config", None, ignore=CISCO_IGNORE),
    Profile("ubiquiti_unifiswitch", "Ubiquiti UniFi Switch", "Ubiquiti", "show running-config", None,
            ignore=CISCO_IGNORE + FASTPATH_IGNORE, version_re=FASTPATH_VERSION, model_re=FASTPATH_MODEL,
            serial_re=FASTPATH_SERIAL, cpe="cpe:2.3:o:ui:unifi_switch_firmware", cpe_version=SEMVER3),
    Profile("eltex", "Eltex MES", "Eltex", "show running-config", "show startup-config", ignore=CISCO_IGNORE),
    Profile("eltex_esr", "Eltex ESR", "Eltex", "show running-config", None, commit=True, ignore=CISCO_IGNORE),
    Profile("ekinops_ek360", "Ekinops 360", "Ekinops", "show running-config", None, family=MERGE, note=VERIFY),
    Profile("oneaccess_oneos", "OneAccess / Ekinops OneOS", "OneAccess", "show running-config", None,
            ignore=CISCO_IGNORE),
    Profile("teldat_cit", "Teldat", "Teldat", "show config", None, family=MERGE, note=VERIFY),
    Profile("digi_transport", "Digi TransPort", "Digi", "type config.da0", None, family=MERGE, note=VERIFY),
    Profile("garderos_grs", "Siemens Garderos GRS", "Siemens", "show configuration running", None,
            family=MERGE, note=VERIFY),
    Profile("audiocode_66", "AudioCodes Mediant (6.6)", "AudioCodes", "show running-config", None,
            family=MERGE, note=VERIFY),
    Profile("audiocode_72", "AudioCodes Mediant (7.2)", "AudioCodes", "show running-config", None,
            family=MERGE, note=VERIFY),
    # Seguridad
    Profile("juniper_screenos", "Juniper NetScreen / ScreenOS", "Juniper", "get config", None,
            inventory="get system", family=MERGE),
    Profile("hillstone_stoneos", "Hillstone StoneOS", "Hillstone", "show configuration", None,
            family=MERGE, note=VERIFY),
    # Fireware CLI: «show sysinfo» trae modelo, serie y versión («12.10.3.B704297» → NVD usa «12.10.3»). Fireware no
    # tiene «show running-config»: «export config to console» saca la configuración en XML (probado en un T40 con
    # Fireware 12.8.1 y un usuario Device Monitor, de solo lectura). La feature key se guarda una vez: «show feature-key»
    # solo lista los ID; «show feature-key ID» trae modelo, vencimiento y cada función. La firma no sale por la CLI:
    # se lee en la Web UI (app.fireware_web) y se guarda el texto que se pega para restaurarla.
    Profile("watchguard_fireware", "WatchGuard Fireware", "WatchGuard", "export config to console", None,
            inventory="show sysinfo", family=MERGE, save=False, license_cmd="show feature-key",
            license_label="Feature key", license_ids=r"(?m)^(?!Feature-Key ID)([A-Za-z0-9][\w.-]{5,})\s+\S+\s+\S+\s*$",
            license_mark=r"(?m)^Signature: [0-9a-f]",
            cpe="cpe:2.3:o:watchguard:fireware", cpe_version=r"^v?(\d+\.\d+(?:\.\d+)?)",
            version_re=[r"(?i)(?:software|fireware|os|system)[ _-]*version\s*[:=]?\s*v?(\d+\.\d+[\w.]*)",
                        r"(?i)Fireware(?: OS)?\s+v?(\d+\.\d+[\w.]*)"],
            model_re=[r"(?im)^\s*(?:model|system model|appliance model)\s*[:=]\s*(\S+)"],
            serial_re=[r"(?im)^\s*serial[ _-]*(?:number|no\.?)?\s*[:=]\s*(\S+)"]),
    # Consolas / acceso fuera de banda
    Profile("opengear_linux", "Opengear", "Opengear", "config -g config", None, inventory="cat /etc/version",
            family=MERGE, save=False),
    Profile("cloudgenix_ion", "Prisma SD-WAN (CloudGenix ION)", "Palo Alto", "dump config", None,
            family=MERGE, save=False, note=VERIFY),
    # Cambium cnPilot E-series: CLI propia que solo acepta «\r» como Enter (driver en app/shell_drivers.py)
    Profile("cambium_cnpilot", "Cambium cnPilot (E-series: e400, e410, e500, e600…)", "Cambium", "show config", None,
            inventory=None, family=MERGE, save=False,
            note="Respaldo con «show config» comprobado en un cnPilot e410 con firmware 3.11.4.1-r3. Solo SSH."),
    # Genérico: para cualquier equipo con CLI por SSH (SonicWall, Riverbed, etc.)
    Profile("generic", "Genérico SSH (defina el comando de respaldo)", "Genérico", "show running-config",
            None, inventory=None, family=MERGE, save=False,
            note="Defina en el dispositivo el 'comando de respaldo personalizado' (el que muestra la "
                 "configuración completa en ese equipo)."),
]

# Firmware: transferencia por SCP (netmiko.file_transfer) + comandos de arranque
_FW = {
    "cisco_ios": {"fs": "flash:", "boot": ["no boot system", "boot system flash:{file}"], "reload": "reload"},
    "cisco_xe": {"fs": "bootflash:", "boot": ["no boot system", "boot system bootflash:{file}"],
                 "reload": "reload"},
    "cisco_nxos": {"fs": "bootflash:", "boot": ["boot nxos bootflash:{file}"], "reload": "reload"},
    "cisco_asa": {"fs": "disk0:", "boot": ["boot system disk0:/{file}"], "reload": "reload"},
    "arista_eos": {"fs": "flash:", "boot": ["boot system flash:{file}"], "reload": "reload"},
    "juniper_junos": {"fs": "/var/tmp", "exec": ["request system software add /var/tmp/{file} no-validate"],
                      "reload": "request system reboot"},
}

# CPE de NVD de perfiles que se definieron sin él (nombres comprobados en el diccionario de NVD): sirven para buscar
# CVE y versiones de firmware nuevas. La regex deja la versión como la escribe NVD («WC.16.11.0012» → «16.11.0012»).
_V3 = r"(\d+\.\d+\.\d+)"
_V2_4 = r"^v?(\d+\.\d+(?:\.\d+){0,2})"
CPE_EXTRA = {
    "cisco_wlc": ("cpe:2.3:o:cisco:wireless_lan_controller_software", _V2_4),
    "hp_procurve": ("cpe:2.3:o:hpe:arubaos-switch", r"(\d+\.\d+\.\d{4})"),
    "aruba_osswitch": ("cpe:2.3:o:hpe:arubaos-switch", r"(\d+\.\d+\.\d{4})"),
    "aruba_os": ("cpe:2.3:o:arubanetworks:arubaos", _V2_4),
    "checkpoint_gaia": ("cpe:2.3:o:checkpoint:gaia_os", r"^(R\d+(?:\.\d+)?)"),
    "f5_tmsh": ("cpe:2.3:a:f5:big-ip_local_traffic_manager", _V3),
    "extreme_exos": ("cpe:2.3:o:extremenetworks:extremexos", _V3),
    "vyos": ("cpe:2.3:o:vyos:vyos", r"^(\d+\.\d+(?:\.\d+)?)"),
    "brocade_fos": ("cpe:2.3:o:broadcom:fabric_operating_system", None),
    "pfsense": (None, r"^(\d+\.\d+(?:\.\d+)?)"),  # «2.7.2-RELEASE» → «2.7.2»
}
for _p in PROFILES:
    if _p.key in CPE_EXTRA:
        _cpe, _rx = CPE_EXTRA[_p.key]
        _p.cpe = _p.cpe or _cpe
        _p.cpe_version = _p.cpe_version or _rx
PROFILE_MAP = {p.key: p for p in PROFILES}
for _k, _fw in _FW.items():
    PROFILE_MAP[_k].firmware = _fw

GENERIC_VERSION = [r"[Vv]ersion[:\s]+([\w.()\-]+)"]
# [ \t]* y no \s*: un valor vacío («Model: ») no debe tomar la línea siguiente como valor
GENERIC_MODEL = [r"[Mm]odel(?: [Nn]umber)?[ \t]*[:=][ \t]*(\S+)", r"Hardware[ \t]*:[ \t]*(\S+)"]
# (no la cabecera de una tabla: «Item  Version  Part number  Serial number  Description» de «show chassis hardware»)
GENERIC_SERIAL = [r"[Ss]erial[ _-]?(?:[Nn]umber|[Nn]o\.?|#)[ \t]*[:=]?[ \t]*(?!(?:Description|Model|Part|Version)\b)(\S+)",
                  r"Processor board ID (\S+)",
                  r"\bS/N[ \t]*[:=][ \t]*(\S+)"]  # «HW S/N: …» (EdgeRouter y otros)


def telnet_supported(key: str) -> bool:
    from netmiko.ssh_dispatcher import CLASS_MAPPER
    return f"{key}_telnet" in CLASS_MAPPER


def scp_supported(key: str) -> bool:
    from netmiko.ssh_dispatcher import FILE_TRANSFER_MAP
    return key in FILE_TRANSFER_MAP


HTTP_ONLY = {"mikrotik_swos"}  # sin SSH: solo respaldo por HTTP (no usan Netmiko)


def unknown_profiles() -> list[str]:
    """device_types de PROFILES que la versión instalada de Netmiko no conoce."""
    from netmiko.ssh_dispatcher import CLASS_MAPPER
    return [p.key for p in PROFILES if p.key not in CLASS_MAPPER and p.key not in HTTP_ONLY]


def get_profile(key: str) -> Profile:
    return PROFILE_MAP.get(key) or Profile(key, key, "Genérico", "show running-config", family=MERGE)


# Líneas de comentario con fecha/hora o contadores que muchos fabricantes añaden al mostrar la configuración.
# Se quitan en todas las plataformas: no son configuración y generarían un «cambio» en cada respaldo.
GLOBAL_IGNORE = [
    r"^!\s*System Up Time", r"^!\s*Current SNTP Synchronized Time",              # Broadcom FastPath, Dell, Netgear
    r"^!\s*Config Created Time",                                                 # Ubiquiti EdgeSwitch, FastPath
    # Cualquier marca: líneas de COMENTARIO (empiezan por !, #, ; o //) con una hora («14:00:09») o un tiempo encendido
    # («174 days, 10 hours…») junto a una palabra de fecha u hora. Son cabeceras que el equipo reescribe en cada lectura;
    # la configuración real nunca está en un comentario, así que no se pierde nada.
    r"(?i)^\s*(!|#|;|//).*\b(up ?time|time|date|created|generated|modified|updated|saved|changed|exported|written|"
    r"last|current)\b.*(\b\d{1,2}:\d{2}(:\d{2})?\b|\b\d+\s*(days?|hours?|hrs?|mins?|minutes?|secs?|seconds?)\b)",
    r"^## Last (commit|changed)", r"^## Generated at ",                           # Junos, Mellanox
    r"^!Last configuration was (updated|saved)",                                  # Huawei
    r"^# \w{3}/\d{2}/\d{4} \d{2}:\d{2}:\d{2} by RouterOS",                        # MikroTik 6.x
    r"^# \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} by RouterOS",                        # MikroTik 7.x
    r"^#conf_file_ver=",                                                          # FortiGate
    r"^# Exported by \S+ on ",                                                    # Check Point Gaia
    r"^#\s*(Generated|Finished|Completed) .*\d{1,2}:\d{2}:\d{2}",                 # Nokia SR OS y otros
    r"^! Startup-config last modified",                                           # Arista
    r"^: Written by ",                                                            # Cisco ASA
    r"^!\s*(Last configuration change|NVRAM config last updated) at ",            # Cisco y clones IOS
    r"^!\s*Time: ",                                                               # Cisco NX-OS
    r"Command Execution Time:",                                                   # Extreme VOSS / EXOS
    r"^#\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +\d{1,2} "
    r"\d{2}:\d{2}:\d{2} \d{4}",                                                  # Extreme VOSS: «# Sun Oct 18 …»
]
# Valores que el equipo vuelve a cifrar con sal aleatoria en cada lectura (no son un cambio real).
# Solo se enmascaran para decidir si hubo cambios: la versión guardada conserva el texto original.
GLOBAL_MASK = [
    r"(\bENC )\S+",                      # FortiGate: «set password ENC <base64>» cambia en cada «show»
]
_GLOBAL_IGNORE_RE = [re.compile(p) for p in GLOBAL_IGNORE]
_GLOBAL_MASK_RE = [re.compile(p) for p in GLOBAL_MASK]


def compare_text(text: str) -> str:
    """Texto normalizado para detectar cambios (sin valores cifrados con sal aleatoria)."""
    for p in _GLOBAL_MASK_RE:
        text = p.sub(r"\1***", text)
    return text


def clean_config(text: str, profile: Profile) -> str:
    """Quita líneas volátiles (marcas de tiempo, checksums) para evitar falsos cambios."""
    pats = [re.compile(p) for p in profile.ignore] + _GLOBAL_IGNORE_RE
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if any(p.search(line) for p in pats):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).strip() + "\n"


def _first(patterns: list[str], text: str) -> str | None:
    for p in patterns:
        for m in re.finditer(p, text, re.MULTILINE):
            value = next((g for g in m.groups() if g), m.group(0)).strip()[:120]
            if re.search(r"[A-Za-z0-9]", value):  # descarta «.......» u otros rellenos
                return value
    return None


# CPE de NVD de los perfiles que no los traen en su definición (comprobados en el diccionario de CPE de NVD).
# cpe: nombre común del producto; cpe_model: uno por modelo (expresión sobre el modelo, plantilla con {0}).
SEMVER3_ANY = r"(\d+\.\d+\.\d+)"
CPE_EXTRA: dict[str, dict] = {
    "cisco_ftd": {"cpe": ("cpe:2.3:a:cisco:firepower_threat_defense", "cpe:2.3:o:cisco:firepower_threat_defense",
                          "cpe:2.3:a:cisco:firepower_threat_defense_software")},
    **{k: {"cpe_model": [(r"\b(s[fgx]\d{3}x?[pe]?-\d+[a-z]*)", "cpe:2.3:o:cisco:{0}_firmware")]}
       for k in ("cisco_s200", "cisco_s300", "cisco_s500")},
    "cisco_ap": {"cpe": ("cpe:2.3:o:cisco:aironet_access_point_firmware", "cpe:2.3:a:cisco:aironet_access_point_software")},
    "cisco_viptela": {"cpe": "cpe:2.3:a:cisco:sd-wan_vedge_cloud",
                      "cpe_model": [(r"\bvedge[- ]?(\d+\w*)", "cpe:2.3:o:cisco:vedge_{0}_firmware")]},
    "huawei_vrpv8": {"cpe_model": [(r"\bCE(12|16|5|6|7|8)\d{2,3}", "cpe:2.3:o:huawei:cloudengine_{0}800_firmware")]},
    "huawei_olt": {"cpe": "cpe:2.3:o:huawei:smartax_ma5800_firmware"},
    "huawei_smartax": {"cpe": "cpe:2.3:o:huawei:smartax_ma5600t_firmware"},
    "sophos_sfos": {"cpe": "cpe:2.3:o:sophos:sfos", "cpe_version": SEMVER3_ANY},
    "dell_os10": {"cpe": ("cpe:2.3:o:dell:networking_os10", "cpe:2.3:o:dell:smartfabric_os10", "cpe:2.3:o:dell:emc_networking_os10")},
    "dell_powerconnect": {"cpe_model": [(r"\b(m?\d{4}[a-z]*)\b", "cpe:2.3:o:dell:emc_powerconnect_{0}_firmware")]},
    "dell_sonic": {"cpe": "cpe:2.3:o:dell:enterprise_sonic_distribution"},
    "tplink_jetstream": {"cpe_model": [(r"\b(?:tl-)?(sg\d{4}[a-z]*)", "cpe:2.3:o:tp-link:tl-{0}_firmware")]},
    "zte_zxros": {"cpe_model": [(r"ZXR10[ _]([\w-]+)", "cpe:2.3:o:zte:zxr10_{0}_firmware")]},
    **{k: {"cpe_model": [(r"\b(C\d{3}\w*)", "cpe:2.3:o:zte:zxa10_{0}_firmware")]} for k in ("zte_olt", "zte_olt_titan")},
    "ruijie_os": {"cpe_model": [(r"\b(rg-[\w-]+)", "cpe:2.3:o:ruijienetworks:{0}_firmware")]},
    "alpine_linux": {"cpe": "cpe:2.3:o:alpinelinux:alpine_linux"},
    "extreme_wing": {"cpe": "cpe:2.3:o:extremenetworks:extremewireless_wing"},
    "netscaler": {"cpe": ("cpe:2.3:a:citrix:netscaler_application_delivery_controller",
                          "cpe:2.3:o:citrix:netscaler_application_delivery_controller_firmware")},
    "adtran_os": {"cpe": "cpe:2.3:o:adtran:aos"},
    "ipinfusion_ocnos": {"cpe": "cpe:2.3:a:ipinfusion:ocnos"},
    "cumulus_linux": {"cpe": ("cpe:2.3:o:nvidia:cumulus_linux", "cpe:2.3:o:cumulusnetworks:cumulus_linux")},
    "dlink_ds": {"cpe_model": [(r"\b(d[egx]s-\d{4}-\w+)", "cpe:2.3:o:dlink:{0}_firmware")]},
    "netgear_prosafe": {"cpe": "cpe:2.3:o:netgear:prosafe_firmware",
                        "cpe_model": [(r"\b([gmx]s\d{3}\w*)", "cpe:2.3:o:netgear:{0}_firmware")]},
    "hirschmann_hios": {"cpe": "cpe:2.3:o:belden:hirschmann_hios"},
    **{k: {"cpe": "cpe:2.3:o:lancom-systems:lcos_sx"} for k in ("lancom_lcossx4", "lancom_lcossx5")},
    "maipu": {"cpe_model": [(r"\b(mp\d{4}\w*(?:-\d+)?)", "cpe:2.3:o:maipu:{0}_firmware")]},
    "yamaha": {"cpe_model": [(r"\b(rtx\d{3,4}\w*)", "cpe:2.3:o:yamaha:{0}")]},
    "iij_seilos": {"cpe_model": [(r"seil[/ _-]?(\w+)", "cpe:2.3:o:iij:seil_{0}_firmware")]},
    "fujitsu_sir": {"cpe_model": [(r"si-r[ _]?(\w+)", "cpe:2.3:o:fujitsu:si-r_{0}_firmware")]},
    "teldat_cit": {"cpe_model": [(r"\b(rs\d{3}\w*)", "cpe:2.3:o:teldat:{0}_firmware")]},
    "digi_transport": {"cpe_model": [(r"\b((?:wr|lr)\d{2}\w*)", "cpe:2.3:o:digi:transport_{0}_firmware")]},
    **{k: {"cpe_model": [(r"mediant[ _-]?([\w-]+)", "cpe:2.3:o:audiocodes:mediant_{0}_firmware")]} for k in ("audiocode_66", "audiocode_72")},
    "juniper_screenos": {"cpe": ("cpe:2.3:o:juniper:screenos", "cpe:2.3:o:juniper:netscreen_screenos")},
    "opengear_linux": {"cpe": "cpe:2.3:a:opengear:opengear"},
}
for _p in PROFILES:
    for _k, _v in CPE_EXTRA.get(_p.key, {}).items():
        setattr(_p, _k, _v)


def model_cpes(profile: Profile, model: str | None) -> list[str]:
    """CPE de NVD que salen del modelo del equipo (Profile.cpe_model)."""
    out = []
    for rx, tpl in profile.cpe_model:
        m = re.search(rx, model or "", re.I)
        if m:
            out.append(tpl.format(*(g.lower().replace(" ", "_") for g in m.groups())))
    return out


def config_serial(config: str | None) -> str | None:
    """Número de serie escrito en la cabecera de la configuración: el /export de un RouterBOARD empieza con
    «# model = RB760iGS» y «# serial number = HN30BV2EWHP» (un CHR no tiene)."""
    m = re.search(r"(?m)^# serial number = (\S+)", config or "")
    return m.group(1) if m else None


def inventory_followup(profile: Profile, text: str | None) -> str | None:
    """El comando de inventario que sale de lo ya leído (Profile.inventory_more), o None."""
    if not profile.inventory_more or not text:
        return None
    m = re.search(profile.inventory_more[0], text)
    return profile.inventory_more[1].format(*m.groups()) if m else None


def parse_inventory(text: str, profile: Profile) -> dict:
    # «Serial Number.................. ABC» (FastPath, Dell, Netgear...) -> «Serial Number: ABC»
    text = re.sub(r"(?m)^(\s*[A-Za-z][\w /()-]*?)\s*\.{3,}\s*", r"\1: ", text)
    return {
        "os_version": _first(profile.version_re + GENERIC_VERSION, text),
        "model": _first(profile.model_re + GENERIC_MODEL, text),
        "serial": _first(profile.serial_re + GENERIC_SERIAL, text),
    }


# drivers propios (pfSense, OPNsense, Alpine) que Netmiko no trae
from . import shell_drivers  # noqa: E402

shell_drivers.register()

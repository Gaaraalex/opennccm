"""Base de datos: motor (SQLite con WAL o PostgreSQL), modelos de SQLAlchemy de todas las tablas, migración al
actualizar (columnas e índices nuevos) y ajustes guardados (get_setting / set_setting, cifrados los secretos)."""
from datetime import datetime

from sqlalchemy import (Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, create_engine,
                        event, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import DATA_DIR, DATABASE_URL, WORKERS

if DATABASE_URL.startswith("sqlite"):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # el grupo de conexiones por omisión (5 + 10) es menor que los trabajos a la vez (respaldos, tareas, páginas):
    # se dimensiona con NCM_WORKERS para que nunca falte una conexión
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 30},
                           pool_size=WORKERS + 8, max_overflow=WORKERS + 8, pool_timeout=60)

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=20, max_overflow=20)

SessionLocal = sessionmaker(engine, expire_on_commit=False)


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


class Base(DeclarativeBase):
    pass


class ApiToken(Base):
    """Token personal para la API (/api/…): actúa con los permisos y grupos de su dueño. Solo se guarda su hash."""
    __tablename__ = "api_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[str] = mapped_column(String(16))  # primeros caracteres, para reconocerlo en la lista
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    client: Mapped[str | None] = mapped_column(String(16))  # «android»: token de la sesión de un teléfono (API móvil)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="viewer")  # admin | operator | viewer
    email: Mapped[str | None] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    theme: Mapped[str] = mapped_column(String(16), default="auto")  # auto | claro | oscuro | contraste
    accent: Mapped[str | None] = mapped_column(String(16))  # color de acento (vacío: cobalto)
    density: Mapped[str | None] = mapped_column(String(8))  # densidad de las tablas: comfy | compact (vacío: cómoda)
    lang: Mapped[str | None] = mapped_column(String(8))  # idioma de la interfaz (vacío: el del navegador)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # seguridad
    totp_secret_enc: Mapped[str | None] = mapped_column(Text)        # verificación en dos pasos (cifrado)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_last_step: Mapped[int] = mapped_column(Integer, default=0)   # impide reutilizar un mismo código
    session_version: Mapped[int] = mapped_column(Integer, default=0)  # cambia al cambiar la clave: cierra sesiones
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_login_ip: Mapped[str | None] = mapped_column(String(64))
    auth_source: Mapped[str] = mapped_column(String(8), default="local")  # local | ldap (Active Directory) | oidc (Azure)
    # permisos (app/perms.py): lista JSON de funciones permitidas; vacío = las de su rol (lo de siempre)
    perms: Mapped[str | None] = mapped_column(Text)
    # administrador maestro: nadie lo puede borrar, desactivar ni quitarle permisos; da y quita las funciones críticas
    is_master: Mapped[bool] = mapped_column(Boolean, default=False)


class Credential(Base):
    __tablename__ = "credentials"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    username: Mapped[str] = mapped_column(String(128))
    password_enc: Mapped[str | None] = mapped_column(Text)
    secret_enc: Mapped[str | None] = mapped_column(Text)  # enable / privilegiado


class DeviceGroup(Base):
    __tablename__ = "device_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)


class NetNode(Base):
    """Nodo de la red (Administración › Nodos): el punto o sitio al que se asignan los equipos; filtra el mapa."""
    __tablename__ = "net_nodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str | None] = mapped_column(String(255))


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=22)
    protocol: Mapped[str] = mapped_column(String(8), default="ssh")
    device_type: Mapped[str] = mapped_column(String(64))
    credential_id: Mapped[int | None] = mapped_column(ForeignKey("credentials.id", ondelete="SET NULL"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("device_groups.id", ondelete="SET NULL"))
    node_id: Mapped[int | None] = mapped_column(ForeignKey("net_nodes.id", ondelete="SET NULL"))  # nodo de la red
    # recolector de una sede que lo respalda (módulo Pro «Recolectores por sede»): asignado a mano; sin asignar, lo decide
    # su ubicación. Sin el módulo no se usa.
    recolector_id: Mapped[int | None] = mapped_column(Integer)
    recolector_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    map_role: Mapped[str | None] = mapped_column(String(16))  # tipo en el mapa elegido por un administrador (vacío: automático)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_rollback: Mapped[bool] = mapped_column(Boolean, default=False)
    autofix_allowed: Mapped[bool] = mapped_column(Boolean, default=True)  # la corrección automática de cumplimiento puede tocarlo
    location: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    # inventario
    model: Mapped[str | None] = mapped_column(String(128))
    serial: Mapped[str | None] = mapped_column(String(128))
    os_version: Mapped[str | None] = mapped_column(String(128))
    inventory_raw_enc: Mapped[str | None] = mapped_column(Text)
    # estado
    last_backup_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_status: Mapped[str] = mapped_column(String(16), default="pending")  # ok | error | pending
    last_error: Mapped[str | None] = mapped_column(Text)
    startup_conflict: Mapped[bool] = mapped_column(Boolean, default=False)
    maintenance_until: Mapped[datetime | None] = mapped_column(DateTime)
    web_url: Mapped[str | None] = mapped_column(String(255))   # interfaz web del equipo (por omisión https://host)
    web_enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # mostrar el botón 🌐 (hay equipos sin web)
    custom_backup_cmd: Mapped[str | None] = mapped_column(Text)   # sustituye al comando del perfil
    baseline_version_id: Mapped[int | None] = mapped_column(Integer)  # versión "línea base"
    baseline_drift: Mapped[bool] = mapped_column(Boolean, default=False)
    neighbors: Mapped[str | None] = mapped_column(Text)  # JSON: vecinos LLDP/CDP del último respaldo (mapa de la red)
    # JSON {"at", "status", "ports"}: puertos físicos y su estado leídos en el último respaldo (app/ports.py)
    ports: Mapped[str | None] = mapped_column(Text)
    health: Mapped[str | None] = mapped_column(Text)  # salud del equipo en el último respaldo (app/devhealth.py)
    # JSON {puerto: última vez con enlace (ISO) o null}: se anota en cada respaldo desde port_seen_since (Puertos sin uso)
    port_seen: Mapped[str | None] = mapped_column(Text)
    port_seen_since: Mapped[datetime | None] = mapped_column(DateTime)
    # licencia del equipo (Profile.license_cmd, p. ej. la feature key de WatchGuard), cifrada; se lee una sola vez
    license_enc: Mapped[str | None] = mapped_column(Text)
    license_at: Mapped[datetime | None] = mapped_column(DateTime)
    # imagen completa .fxi de WatchGuard (app/fxi.py): credencial de administrador, clave de cifrado, frecuencia, cuántas
    # guardar y el receptor FTP temporal (dirección por la que llega el Firebox, puerto de control y pasivos)
    fxi_cred_id: Mapped[int | None] = mapped_column(ForeignKey("credentials.id", ondelete="SET NULL"))
    fxi_key_enc: Mapped[str | None] = mapped_column(Text)
    fxi_freq: Mapped[str | None] = mapped_column(String(16))
    fxi_keep: Mapped[int | None] = mapped_column(Integer)
    fxi_addr: Mapped[str | None] = mapped_column(String(64))
    fxi_port: Mapped[int | None] = mapped_column(Integer)
    fxi_pasv: Mapped[str | None] = mapped_column(String(16))
    fxi_fails: Mapped[int] = mapped_column(Integer, default=0)
    fxi_last_at: Mapped[datetime | None] = mapped_column(DateTime)
    # archivos .backup y .rsc de MikroTik (app/mtfiles.py): otra credencial (vacío = la del equipo), clave del .backup,
    # frecuencia, cuántos guardar, fallos seguidos, último bien y el último resultado de permisos (JSON)
    mtb_cred_id: Mapped[int | None] = mapped_column(ForeignKey("credentials.id", ondelete="SET NULL"))
    mtb_key_enc: Mapped[str | None] = mapped_column(Text)
    mtb_freq: Mapped[str | None] = mapped_column(String(16))
    mtb_keep: Mapped[int | None] = mapped_column(Integer)
    mtb_fails: Mapped[int] = mapped_column(Integer, default=0)
    mtb_last_at: Mapped[datetime | None] = mapped_column(DateTime)
    mtb_perm: Mapped[str | None] = mapped_column(Text)
    # tablas MAC y ARP (app/macfind.py): cuándo se leyeron por última vez y, si no se pudo, por qué
    tables_at: Mapped[datetime | None] = mapped_column(DateTime)
    tables_note: Mapped[str | None] = mapped_column(String(255))
    # aviso de vecino nuevo o perdido (app/nbwatch.py): ya se tomó la primera lectura como conocida
    nb_tracked: Mapped[bool] = mapped_column(Boolean, default=False)
    # equipo retirado (dañado, reemplazado, devuelto: app/retire.py). Queda desactivado y aislado, con todo su historial,
    # renombrado «NOMBRE (n)» y sin dirección, para que su reemplazo use el nombre y la IP; aquí quedan los originales
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    retired_by: Mapped[str | None] = mapped_column(String(64))
    retired_reason: Mapped[str | None] = mapped_column(String(16))  # damaged | replaced | returned | other
    retired_note: Mapped[str | None] = mapped_column(Text)
    orig_name: Mapped[str | None] = mapped_column(String(128), index=True)
    orig_host: Mapped[str | None] = mapped_column(String(255))
    replaced_by_id: Mapped[int | None] = mapped_column(Integer)  # el equipo que lo reemplazó
    replaces_id: Mapped[int | None] = mapped_column(Integer)     # (en el reemplazo) el retirado al que reemplaza
    # otro aparato en la misma ficha (app/units.py): cuándo, la serie anterior, la ficha de donde vino, la línea base
    # de cada aparato que estuvo (JSON) y, en las OLT ZTE, la serie de cada tarjeta (JSON)
    replaced_at: Mapped[datetime | None] = mapped_column(DateTime)
    replaced_serial: Mapped[str | None] = mapped_column(String(128))
    moved_from_id: Mapped[int | None] = mapped_column(Integer)
    unit_baselines: Mapped[str | None] = mapped_column(Text)
    unit_parts: Mapped[str | None] = mapped_column(Text)

    credential = relationship("Credential", foreign_keys=[credential_id])
    group = relationship("DeviceGroup")
    node = relationship("NetNode")
    versions = relationship("ConfigVersion", back_populates="device", cascade="all, delete-orphan",
                            passive_deletes=True)


class ConfigVersion(Base):
    __tablename__ = "config_versions"
    # índices que «cubren» las consultas de conteo (panel, analítica, línea de tiempo): sin ellos, SQLite tiene que
    # leer cada fila entera, con el texto de la configuración, para llegar a la fecha
    __table_args__ = (Index("ix_cv_kind_created", "kind", "created_at", "device_id", "trigger", "username"),
                      Index("ix_cv_device_kind", "device_id", "kind", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="running")  # running | startup
    content_enc: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # manual|scheduled|syslog|push
    username: Mapped[str | None] = mapped_column(String(64))
    label: Mapped[str | None] = mapped_column(String(128))  # p.ej. "baseline"
    fw_version: Mapped[str | None] = mapped_column(String(64))  # firmware del equipo en esa copia (app/fwtag.py)
    # serie del aparato de esa copia (None: sin registrar; "": no se pudo leer) y protegida de la retención (app/units.py)
    serial: Mapped[str | None] = mapped_column(String(128), index=True)
    protected: Mapped[bool | None] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    device = relationship("Device", back_populates="versions")


class FxiImage(Base):
    """Imagen .fxi de un Firebox (app/fxi.py): el archivo está en DATA_DIR/fxi/<equipo>/; su clave, cifrada aquí."""
    __tablename__ = "fxi_images"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(128))
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # manual | scheduled
    username: Mapped[str | None] = mapped_column(String(64))
    key_enc: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    fw_version: Mapped[str | None] = mapped_column(String(64))  # Fireware con el que se creó (desde 2.45.5)
    serial: Mapped[str | None] = mapped_column(String(128))  # del aparato que lo creó (app/units.py)
    # protegida (app/fullcopy.py): no se borra sola; la última de cada versión de firmware, o a mano por un administrador
    protected: Mapped[bool | None] = mapped_column(Boolean, default=False)
    protect_note: Mapped[str | None] = mapped_column(String(160))


class MtBackup(Base):
    """Archivos .backup y .rsc de un MikroTik (app/mtfiles.py), traídos juntos: están en DATA_DIR/mtfiles/<equipo>/
    como bk-<id>.backup y bk-<id>.rsc; la clave del .backup, cifrada aquí. Sin .backup (cuenta que solo puede el .rsc):
    backup_size 0 y key_enc vacío."""
    __tablename__ = "mt_backups"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    backup_size: Mapped[int] = mapped_column(Integer, default=0)
    backup_sha256: Mapped[str | None] = mapped_column(String(64))
    encryption: Mapped[str | None] = mapped_column(String(8))  # AES | RC4 | "" (sin cifrar)
    rsc_size: Mapped[int] = mapped_column(Integer, default=0)
    rsc_sha256: Mapped[str | None] = mapped_column(String(64))
    ros_version: Mapped[str | None] = mapped_column(String(32))
    serial: Mapped[str | None] = mapped_column(String(128))  # del aparato que los creó (app/units.py)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # manual | scheduled
    username: Mapped[str | None] = mapped_column(String(64))
    key_enc: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    # protegida (app/fullcopy.py): no se borra sola; la última de cada versión de firmware, o a mano por un administrador
    protected: Mapped[bool | None] = mapped_column(Boolean, default=False)
    protect_note: Mapped[str | None] = mapped_column(String(160))


class Policy(Base):
    __tablename__ = "policies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    device_type_filter: Mapped[str | None] = mapped_column(String(255))  # regex sobre device_type
    group_id: Mapped[int | None] = mapped_column(ForeignKey("device_groups.id", ondelete="SET NULL"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # corrección automática (app/autofix.py): apagada por defecto; ventana de días (lunes = 0) y horas «HH:MM»
    autofix: Mapped[bool] = mapped_column(Boolean, default=False)
    autofix_days: Mapped[str | None] = mapped_column(String(7), default="0123456")
    autofix_from: Mapped[str | None] = mapped_column(String(5))
    autofix_to: Mapped[str | None] = mapped_column(String(5))
    autofix_by: Mapped[str | None] = mapped_column(String(64))  # quién la activó: solo corrige los equipos que él ve
    rules = relationship("Rule", cascade="all, delete-orphan", passive_deletes=True)


class Rule(Base):
    __tablename__ = "rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("policies.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(32))  # must_contain | must_not_contain
    pattern: Mapped[str] = mapped_column(Text)      # regex multilínea
    severity: Mapped[str] = mapped_column(String(16), default="major")  # critical|major|minor
    remediation: Mapped[str | None] = mapped_column(Text)  # comandos de corrección
    # elegida para la corrección automática: huella del patrón y los comandos aprobados (si cambian, deja de aplicarse)
    autofix_sig: Mapped[str | None] = mapped_column(String(32))


class ComplianceResult(Base):
    __tablename__ = "compliance_results"
    __table_args__ = (Index("ix_cr_policy_passed", "policy_id", "passed", "device_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("policies.id", ondelete="CASCADE"))
    rule_id: Mapped[int] = mapped_column(ForeignKey("rules.id", ondelete="CASCADE"))
    passed: Mapped[bool] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    rule = relationship("Rule")
    policy = relationship("Policy")
    device = relationship("Device")


class AutoFixRun(Base):
    """Historial de la corrección automática de cumplimiento (app/autofix.py): un intento por equipo y política."""
    __tablename__ = "autofix_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    device_name: Mapped[str] = mapped_column(String(128))
    policy_id: Mapped[int | None] = mapped_column(ForeignKey("policies.id", ondelete="SET NULL"))
    policy_name: Mapped[str] = mapped_column(String(128))
    rule_ids: Mapped[str] = mapped_column(Text, default="[]")
    rule_names: Mapped[str] = mapped_column(Text, default="[]")
    # running | applied | rolled_back | rollback_failed | failed | blocked
    status: Mapped[str] = mapped_column(String(16), default="running")
    message: Mapped[str | None] = mapped_column(Text)
    output: Mapped[str | None] = mapped_column(Text)
    version_before_id: Mapped[int | None] = mapped_column(Integer)
    version_after_id: Mapped[int | None] = mapped_column(Integer)
    hold: Mapped[bool] = mapped_column(Boolean, default=True)  # cuenta para las 24 h de espera («Reintentar» lo quita)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class Configlet(Base):
    __tablename__ = "configlets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16), default="config")  # config | exec
    body: Mapped[str] = mapped_column(Text)  # plantilla Jinja2
    device_type_filter: Mapped[str | None] = mapped_column(String(255))


class ChangeRequest(Base):
    __tablename__ = "change_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)            # plantilla Jinja2 de comandos
    variables: Mapped[str | None] = mapped_column(Text)  # JSON
    device_ids: Mapped[str] = mapped_column(Text)        # JSON
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # pending | approved | running | done | partial | failed | rejected
    requested_by: Mapped[str] = mapped_column(String(64))
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    review_comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[str | None] = mapped_column(Text)
    is_rollback: Mapped[bool] = mapped_column(Boolean, default=False)
    kind: Mapped[str] = mapped_column(String(16), default="config")  # config | firmware
    firmware_id: Mapped[int | None] = mapped_column(Integer)
    reload: Mapped[bool] = mapped_column(Boolean, default=False)
    rollback_version_id: Mapped[int | None] = mapped_column(Integer)  # reversión: a qué versión vuelve
    notes: Mapped[str | None] = mapped_column(Text)  # avisos de la reversión: lo que hay que revisar a mano
    run_at: Mapped[datetime | None] = mapped_column(DateTime)  # aprobada para ejecutarse a esa hora (ventana de mantenimiento)


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(32))  # backup | compliance | cve | configlet
    cron: Mapped[str] = mapped_column(String(64))    # crontab de 5 campos
    group_id: Mapped[int | None] = mapped_column(ForeignKey("device_groups.id", ondelete="SET NULL"))
    configlet_id: Mapped[int | None] = mapped_column(ForeignKey("configlets.id", ondelete="CASCADE"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run: Mapped[datetime | None] = mapped_column(DateTime)
    group = relationship("DeviceGroup")


class Event(Base):
    __tablename__ = "events"
    # (por «id» y no por fecha: las listas de alarmas van de la más nueva a la más vieja por «id»)
    __table_args__ = (Index("ix_events_ack_id", "acknowledged", "id", "severity", "category", "device_id"),
                      Index("ix_events_device", "device_id", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    severity: Mapped[str] = mapped_column(String(16), default="info")  # info|warning|major|critical
    category: Mapped[str] = mapped_column(String(32))
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"))
    message: Mapped[str] = mapped_column(Text)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    device = relationship("Device")


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    username: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(String(64))


class Vulnerability(Base):
    __tablename__ = "vulnerabilities"
    __table_args__ = (Index("ix_vulns_severity", "severity", "device_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    cve_id: Mapped[str] = mapped_column(String(32))
    score: Mapped[float | None] = mapped_column(Float)
    severity: Mapped[str | None] = mapped_column(String(16))
    description: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(String(512))
    found_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    device = relationship("Device")


class UserGroup(Base):
    """Restringe a un usuario (no admin) a los equipos de ciertos grupos. Sin filas = todos."""
    __tablename__ = "user_groups"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("device_groups.id", ondelete="CASCADE"), primary_key=True)


class EolEntry(Base):
    """Fechas de fin de venta / fin de soporte por modelo (manual, CSV o API Cisco EoX)."""
    __tablename__ = "eol_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    vendor: Mapped[str | None] = mapped_column(String(64))
    model_pattern: Mapped[str] = mapped_column(String(255))  # regex sobre el modelo del inventario
    end_of_sale: Mapped[datetime | None] = mapped_column(DateTime)
    end_of_sw_maintenance: Mapped[datetime | None] = mapped_column(DateTime)
    end_of_support: Mapped[datetime | None] = mapped_column(DateTime)  # último día de soporte
    replacement: Mapped[str | None] = mapped_column(String(255))
    url: Mapped[str | None] = mapped_column(String(512))
    source: Mapped[str] = mapped_column(String(16), default="manual")


class FirmwareImage(Base):
    __tablename__ = "firmware_images"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), unique=True)
    device_type_filter: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[str | None] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer, default=0)
    md5: Mapped[str] = mapped_column(String(32))
    sha256: Mapped[str | None] = mapped_column(String(64))  # (las cargadas antes de 2.41 no lo tienen: se calcula al usarlas)
    vendor_sum: Mapped[str | None] = mapped_column(String(64))  # MD5 o SHA-256 publicado por el fabricante, ya comprobado
    uploaded_by: Mapped[str | None] = mapped_column(String(64))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class FirmwareJob(Base):
    """Avance de cada equipo en una solicitud de firmware (app/firmware.py): tanda, paso, porcentaje de la copia y lo
    que pasó. También guarda la comprobación previa («Comprobar los equipos»), con kind="check"."""
    __tablename__ = "firmware_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    cr_id: Mapped[int] = mapped_column(ForeignKey("change_requests.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8), default="run")  # run | check
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"))
    device_name: Mapped[str] = mapped_column(String(128))
    batch: Mapped[int] = mapped_column(Integer, default=1)
    # queued | backup | space | copy | verify | install | reboot | checking | done | failed | skipped | stopped
    stage: Mapped[str] = mapped_column(String(16), default="queued")
    pct: Mapped[int | None] = mapped_column(Integer)
    message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class FirmwareUpdate(Base):
    """Última comprobación de actualizaciones de firmware de un equipo (ver fwupdates.py)."""
    __tablename__ = "firmware_updates"
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="unknown")  # update | current | unknown | error
    source: Mapped[str | None] = mapped_column(String(16))   # mikrotik | ubiquiti | nvd
    current: Mapped[str | None] = mapped_column(String(128))
    target: Mapped[str | None] = mapped_column(String(64))   # versión recomendada (la más nueva de su rama)
    latest: Mapped[str | None] = mapped_column(String(64))   # la más nueva conocida (puede ser otra rama)
    notes_url: Mapped[str | None] = mapped_column(String(512))
    changelog: Mapped[str | None] = mapped_column(Text)
    download_url: Mapped[str | None] = mapped_column(String(512))
    sha256: Mapped[str | None] = mapped_column(String(64))
    size: Mapped[int | None] = mapped_column(Integer)
    fixed_cves: Mapped[str | None] = mapped_column(Text)     # JSON [[id, severidad], …]: CVE que la nueva ya no tiene
    fixed_for: Mapped[str | None] = mapped_column(String(64))
    open_cves: Mapped[int | None] = mapped_column(Integer)   # CVE que siguen afectando a la versión nueva
    detail: Mapped[str | None] = mapped_column(Text)         # motivo cuando no hay fuente o hubo un error
    notified: Mapped[str | None] = mapped_column(String(64))  # versión ya avisada en Alarmas
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)


class ConsoleSession(Base):
    """Una sesión de la consola web (Operar › Consola): quién, en qué equipo, cuánto duró y su grabación en disco."""
    __tablename__ = "console_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"))
    device_name: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    ip: Mapped[str | None] = mapped_column(String(64))
    commands: Mapped[int] = mapped_column(Integer, default=0)
    danger: Mapped[bool] = mapped_column(Boolean, default=False)   # hubo un comando que puede cortar el servicio
    recorded: Mapped[bool] = mapped_column(Boolean, default=False)  # hay grabación (DATA_DIR/console/rec/<id>.jsonl)


class ConsoleAccessRequest(Base):
    """Pedido de consola en un equipo cuyo grupo exige aprobación (Operar › Consola › Acceso)."""
    __tablename__ = "console_access_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"))
    reason: Mapped[str] = mapped_column(Text)
    hours: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | approved | rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    until: Mapped[datetime | None] = mapped_column(DateTime)
    device = relationship("Device")


class Recipe(Base):
    """Receta propia de un usuario (las incluidas en OpenNCCM están en app/recipes.py)."""
    __tablename__ = "recipes"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    data: Mapped[str] = mapped_column(Text)  # JSON: name, vendor, os, cat, intro, vars, steps
    uses: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class AiUsage(Base):
    """Una pregunta al asistente IA: para el límite diario y el uso del mes (los textos van a Auditoría, no aquí)."""
    __tablename__ = "ai_usage"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)


class AiChat(Base):
    """Conversación del chat del asistente (barra superior), por usuario: la última se retoma; «+» empieza otra."""
    __tablename__ = "ai_chats"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    messages: Mapped[str] = mapped_column(Text, default="[]")  # JSON: preguntas y respuestas (con sus acciones)


class KbCase(Base):
    """Caso de la base de conocimiento (Equipo › Base de conocimiento): cómo se resolvió algo en la red."""
    __tablename__ = "kb_cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    category: Mapped[str] = mapped_column(String(32), default="")  # respaldos | conectividad | cambios | …
    vendor: Mapped[str | None] = mapped_column(String(64))
    os_version: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)  # draft | review | published | archived
    symptom: Mapped[str] = mapped_column(Text, default="")
    cause: Mapped[str] = mapped_column(Text, default="")
    steps: Mapped[str] = mapped_column(Text, default="[]")  # JSON: [{"t": texto, "c": comando, "hid": se ocultó una clave}]
    verify: Mapped[str] = mapped_column(Text, default="")
    prevent: Mapped[str] = mapped_column(Text, default="")
    ai_marks: Mapped[str | None] = mapped_column(Text)  # JSON: campos propuestos por el asistente que faltan revisar
    author: Mapped[str] = mapped_column(String(64), index=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    review_comment: Mapped[str | None] = mapped_column(Text)  # «Pedir cambios»
    source_kind: Mapped[str | None] = mapped_column(String(16))  # event | change | console
    source_id: Mapped[int | None] = mapped_column(Integer)
    console_id: Mapped[int | None] = mapped_column(Integer)  # grabación de consola enlazada
    archived_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)


class KbCaseDevice(Base):
    __tablename__ = "kb_case_devices"
    case_id: Mapped[int] = mapped_column(ForeignKey("kb_cases.id", ondelete="CASCADE"), primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)


class KbVersion(Base):
    """Cada versión publicada de un caso (v1, v2…): el contenido completo en JSON."""
    __tablename__ = "kb_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("kb_cases.id", ondelete="CASCADE"), index=True)
    n: Mapped[int] = mapped_column(Integer)
    data: Mapped[str] = mapped_column(Text)
    note: Mapped[str] = mapped_column(String(255), default="")
    author: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class KbProposal(Base):
    """«Proponer cambio» sobre un caso publicado: espera la revisión de un admin (el caso sigue como estaba)."""
    __tablename__ = "kb_proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("kb_cases.id", ondelete="CASCADE"), index=True)
    data: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="review")  # review | approved | returned
    review_comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class KbComment(Base):
    __tablename__ = "kb_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("kb_cases.id", ondelete="CASCADE"), index=True)
    username: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class KbVote(Base):
    """«Me sirvió»: un voto por persona y caso."""
    __tablename__ = "kb_votes"
    case_id: Mapped[int] = mapped_column(ForeignKey("kb_cases.id", ondelete="CASCADE"), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class KbPending(Base):
    """«Falta documentar»: algo que se cerró sin caso (alarma crítica, cambio revertido, sesión larga de consola)."""
    __tablename__ = "kb_pending"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # event | change | console
    source_id: Mapped[int] = mapped_column(Integer)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(255))
    detail: Mapped[str] = mapped_column(Text, default="")
    assignee: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    state: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | documented | linked | dismissed
    case_id: Mapped[int | None] = mapped_column(ForeignKey("kb_cases.id", ondelete="SET NULL"))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    overdue_sent: Mapped[bool] = mapped_column(Boolean, default=False)  # ya se avisó al admin de los 5 días


class MacSeen(Base):
    """Historial MAC → puerto (tabla MAC, kind «mac») e IP → MAC (tabla ARP, kind «arp») de cada equipo (app/macfind.py).
    Se ve «ahora» si last_seen coincide con la última lectura del equipo (Device.tables_at)."""
    __tablename__ = "mac_seen"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(4))  # mac | arp
    mac: Mapped[str] = mapped_column(String(12), index=True)  # «AABBCCDDEEFF»
    ip: Mapped[str | None] = mapped_column(String(45), index=True)
    port: Mapped[str] = mapped_column(String(64), default="")
    vlan: Mapped[str | None] = mapped_column(String(16))
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)


class NeighborState(Base):
    """Un vecino de un equipo (LLDP, CDP, MNDP o RoMON) y su estado para el aviso de vecino nuevo o perdido (app/nbwatch.py).
    status: ok | new (apareció y no se marcó como conocido) | lost (faltó en N lecturas seguidas)."""
    __tablename__ = "neighbor_states"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(160))
    port: Mapped[str] = mapped_column(String(64), default="")
    remote_port: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str | None] = mapped_column(String(128))
    mac: Mapped[str | None] = mapped_column(String(17))
    ip: Mapped[str | None] = mapped_column(String(45))
    platform: Mapped[str | None] = mapped_column(String(128))
    caps: Mapped[str | None] = mapped_column(String(64))
    proto: Mapped[str] = mapped_column(String(8), default="lldp")
    romon: Mapped[bool] = mapped_column(Boolean, default=False)
    hops: Mapped[int | None] = mapped_column(Integer)
    via: Mapped[str | None] = mapped_column(String(17))
    status: Mapped[str] = mapped_column(String(8), default="ok")
    known: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    missing: Mapped[int] = mapped_column(Integer, default=0)
    lost_from: Mapped[datetime | None] = mapped_column(DateTime)  # última lectura en que se vio antes de faltar
    lost_at: Mapped[datetime | None] = mapped_column(DateTime)
    back_at: Mapped[datetime | None] = mapped_column(DateTime)
    back_after: Mapped[int | None] = mapped_column(Integer)  # segundos que faltó
    event_id: Mapped[int | None] = mapped_column(Integer)


class ConsoleFavorite(Base):
    """Comando favorito de la consola (app/favorites.py): de un usuario o compartido con todos (solo administradores).
    family: familia de equipos (favorites.family_of) o «*» para todos los equipos."""
    __tablename__ = "console_favorites"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), index=True)
    shared: Mapped[bool] = mapped_column(Boolean, default=False)
    family: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(64))
    command: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(8), default="send")  # send | type («Solo escribir»)
    pos: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


SECRET_SETTINGS = {"git_token", "smtp_password", "cisco_api_secret", "dr_remote_password", "ldap_bind_password", "oidc_client_secret",
                   "nvd_api_key", "ai_key_anthropic", "ai_key_openai", "ai_key_gemini", "ai_key_mistral", "ai_key_compat", "zabbix_token", "licencia_clave", "licencia_sello",
                   "licencia_pedido"}


def init_db():
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _add_missing_indexes()
    _migrate_themes()
    _migrate_fullcopy_freq()
    from . import units
    units.migrate()
    _ensure_master()


def _ensure_master():
    """Al actualizar (2.39): si no hay administrador maestro, lo es el primer administrador activo (el más antiguo)."""
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(User.is_master.is_(True))) is not None:
            return
        first = db.scalar(select(User).where(User.role == "admin", User.active.is_(True)).order_by(User.id))
        if first is not None:
            first.is_master = True
            db.commit()


# Rediseño «Señal» (1.9): los 10 temas pasan a 4 temas + un color de acento; nadie pierde «su» color.
OLD_THEMES = {"noche": ("oscuro", "cobalto"), "bosque": ("claro", "bosque"), "arena": ("claro", "arena"),
              "lavanda": ("claro", "lavanda"), "oceano": ("oscuro", "oceano"), "atardecer": ("oscuro", "atardecer"),
              "grafito": ("oscuro", "grafito")}


def _migrate_fullcopy_freq():
    """2.45.5: las copias completas (.fxi, .backup/.rsc) pasan a «Al cambiar» por omisión. Los equipos que tenían la
    semanal (la de antes por omisión) pasan una sola vez a «Al cambiar»; «Diario» y «Solo manual» se respetan."""
    if get_setting("fullcopy_freq_migrated") == "1":
        return
    with SessionLocal() as db:
        for d in db.scalars(select(Device).where((Device.fxi_freq == "weekly") | (Device.mtb_freq == "weekly"))):
            if d.fxi_freq == "weekly":
                d.fxi_freq = "change"
            if d.mtb_freq == "weekly":
                d.mtb_freq = "change"
        db.commit()
    set_setting("fullcopy_freq_migrated", "1")


def _migrate_themes():
    with SessionLocal() as db:
        changed = False
        for u in db.scalars(select(User).where(User.theme.in_(list(OLD_THEMES)))):
            u.theme, u.accent = OLD_THEMES[u.theme]
            changed = True
        if changed:
            db.commit()


def _add_missing_columns():
    """Migración mínima al actualizar: agrega columnas nuevas a tablas existentes."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}"
                default = getattr(col.default, "arg", None)
                if isinstance(default, bool):
                    ddl += f" DEFAULT {'1' if default else '0'}" if engine.dialect.name == "sqlite" \
                        else f" DEFAULT {str(default).upper()}"
                elif isinstance(default, (int, str)):
                    ddl += f" DEFAULT '{default}'" if isinstance(default, str) else f" DEFAULT {default}"
                conn.execute(text(ddl))


def _add_missing_indexes():
    """Al actualizar: crea los índices nuevos en tablas que ya existían («create_all» solo los crea con la tabla)."""
    for table in Base.metadata.sorted_tables:
        for ix in table.indexes:
            ix.create(engine, checkfirst=True)


def get_setting(key: str, default: str = "") -> str:
    from .crypto import decrypt
    with SessionLocal() as db:
        s = db.get(Setting, key)
        if not s or s.value is None:
            return default
        return decrypt(s.value) if key in SECRET_SETTINGS else s.value


def set_setting(key: str, value: str):
    from .crypto import encrypt
    with SessionLocal() as db:
        s = db.get(Setting, key) or Setting(key=key)
        s.value = encrypt(value) if key in SECRET_SETTINGS else value
        db.merge(s)
        db.commit()


def audit(username: str, action: str, detail: str = "", ip: str | None = None):
    with SessionLocal() as db:
        db.add(AuditLog(username=username, action=action, detail=detail[:4000], ip=ip))
        db.commit()


__all__ = ["select"]

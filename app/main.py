"""Aplicación web OpenNCCM (FastAPI)."""
from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.orm import defer, selectinload
from starlette.middleware.sessions import SessionMiddleware

from . import perms, reports, scheduler, services
from .auth import (ROLES, Forbidden, LoginRequired, TwoFactorSetupRequired, check_device, clear_settings_cache,
                   device_scope, filter_ids, require, start_session, user_group_ids)
from .config import BASE_DIR, TLS_CA
from .crypto import (KeyMismatch, decrypt, dummy_verify, encrypt, hash_password, needs_rehash, password_problem,
                     session_secret, try_decrypt, verify_password)
from .db import (AuditLog, AutoFixRun, ChangeRequest, ComplianceResult, Configlet, ConfigVersion, Credential, Device,
                 DeviceGroup, Event, FirmwareImage, Policy, Rule, SessionLocal, Schedule, User, UserGroup,
                 Vulnerability, audit,
                 get_setting, init_db, now, set_setting)
from . import extauth
from .drivers import PROFILE_MAP, get_profile
from .i18n import LANGS, LangMiddleware, N_, _, _f
from .web import csv_response, flash, go, ip, log_action, render

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("opennccm")


@asynccontextmanager
def _note_version():
    """Recuerda la versión instalada. Si cambió respecto a la anterior (una actualización, no una instalación nueva),
    deja pendiente el aviso «Apoya OpenNCCM» para el primer administrador que entre."""
    from datetime import timedelta

    from . import __version__
    prev = get_setting("installed_version", "")
    if prev == __version__:
        return
    with SessionLocal() as db:  # instalaciones anteriores a este ajuste: si hay actividad de hace tiempo, es una actualización
        old = db.scalar(select(func.count(AuditLog.id)).where(AuditLog.created_at < now() - timedelta(hours=1))) or 0
    if (prev or old) and get_setting("donate_shown", "") != __version__:
        set_setting("donate_pending", __version__)
    set_setting("installed_version", __version__)


async def lifespan(_app):
    init_db()
    try:
        from . import promod
        promod.load_all(_app)  # módulos Pro instalados (firmados) que la licencia incluye
    except Exception:  # noqa: BLE001 — un módulo nunca impide que arranque
        log.exception("No se pudieron cargar los módulos Pro")
    try:
        from .console import close_orphans
        close_orphans()  # sesiones de consola que quedaron abiertas al reiniciarse el servidor
    except Exception:  # noqa: BLE001
        log.exception("No se pudieron cerrar las sesiones de consola huérfanas")
    try:
        _note_version()
    except Exception:  # noqa: BLE001 — un aviso no debe impedir que arranque
        log.exception("No se pudo registrar la versión instalada")
    try:
        n = services.refresh_inventory_from_raw()
        if n:
            log.info("Inventario actualizado desde la última salida guardada en %d equipos", n)
    except Exception:  # noqa: BLE001
        log.exception("No se pudo releer el inventario guardado")
    try:
        from .compliance_packs import seed_new_packs
        with SessionLocal() as db:
            if db.scalar(select(func.count(User.id))):  # solo en instalaciones ya creadas (las nuevas usan «seed»)
                n = seed_new_packs(db)
                if n:
                    log.info("Cargados %d paquetes de cumplimiento nuevos", n)
                from .compliance_packs import drop_example_fixes
                n = drop_example_fixes(db)
                if n:
                    log.info("Quitadas %d correcciones de cumplimiento con direcciones de ejemplo", n)
                from .compliance_packs import fix_rule_patterns
                n = fix_rule_patterns(db)
                if n:
                    log.info("Corregidas %d reglas de cumplimiento con la condición al revés", n)
                from .favorites import split_bsd_family
                n = split_bsd_family(db)
                if n:
                    log.info("Favoritos de pfSense / OPNsense repartidos entre las dos familias: %d", n)
                from .configlets_seed import seed_new_configlets
                n = seed_new_configlets(db)
                if n:
                    log.info("Agregados %d configlets y scripts nuevos", n)
    except Exception:  # noqa: BLE001
        log.exception("No se pudieron cargar los paquetes de cumplimiento nuevos")
    scheduler.start()
    yield
    scheduler.scheduler.shutdown(wait=False)


app = FastAPI(title="OpenNCCM", lifespan=lifespan, docs_url=None, redoc_url=None)
from .mobile_app import MobileBridge  # noqa: E402

app.add_middleware(MobileBridge)  # acciones de la app Android con su token (dentro de la sesión, para leer los avisos)
app.add_middleware(LangMiddleware)  # va dentro de la sesión: lee el idioma elegido
app.add_middleware(SessionMiddleware, secret_key=session_secret(), same_site="strict",
                   https_only=os.environ.get("NCM_SECURE_COOKIE", "0") == "1", max_age=30 * 24 * 3600,  # cada sesión lleva su caducidad (auth.start_session)
                   session_cookie="opennccm")


class _Gzip:
    """Comprime las respuestas (la lista de 2000 equipos son 4 MB de HTML; comprimida, unos 200 KB; también el JSON de
    la app y los .css/.js). No las que llegan en vivo línea a línea (ping, traceroute de la consola): gzip las
    retendría hasta juntar bastante y dejarían de verse al momento."""
    LIVE = ("/console/tools",)

    def __init__(self, app):
        from starlette.middleware.gzip import GZipMiddleware
        self.app, self.gz = app, GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not scope.get("path", "").startswith(self.LIVE):
            return await self.gz(scope, receive, send)
        return await self.app(scope, receive, send)


app.add_middleware(_Gzip)

# Cabeceras de seguridad en todas las respuestas (también sin nginx)
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'self'; "
       "form-action 'self'; frame-ancestors 'none'")


@app.middleware("http")
async def standby_role(request: Request, call_next):
    """Alta disponibilidad: un servidor que no es el activo solo atiende lo del módulo (latido, réplica) y una página que
    dice cuál es el activo. Sin el módulo, el rol es siempre «activo» y esto no hace nada."""
    from . import prohooks
    if prohooks.rol() != "activo":
        p = request.url.path
        if not (p.startswith("/static/") or p == "/healthz" or any(p.startswith(x) for x in prohooks.standby_allow)):
            # va antes de LangMiddleware: el idioma sale del navegador o del de fábrica (sin sesión)
            from .auth import cached_setting
            from .i18n import pick_lang, set_lang
            try:
                default = cached_setting("default_lang", "es") or "es"
            except Exception:  # noqa: BLE001
                default = "es"
            set_lang(pick_lang(None, request.headers.get("accept-language"), default))
            if prohooks.standby_page is not None:
                try:
                    return prohooks.standby_page(request)
                except Exception:  # noqa: BLE001
                    log.exception("Página de espera del módulo de alta disponibilidad")
            from fastapi.responses import PlainTextResponse
            return PlainTextResponse(_("Este servidor está en espera: usa el servidor activo."), status_code=503)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("Content-Security-Policy", CSP)
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if not request.url.path.startswith("/static/") and resp.headers.get("content-type", "").startswith("text/html"):
        h.setdefault("Cache-Control", "no-store")  # páginas con datos: no quedan en caché tras cerrar sesión
    elif request.url.path.startswith("/static/") and request.query_params.get("v") and resp.status_code == 200:
        # «?v=versión-hash» cambia con cada versión: el navegador no vuelve a preguntar por el archivo en cada página
        h["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.exception_handler(LoginRequired)
async def _login_required(request, _exc):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "unauthorized", "detail": "Falta un token de API válido (Authorization: Bearer …)"}, 401)
    return go("/login")


@app.exception_handler(TwoFactorSetupRequired)
async def _setup_2fa(request, _exc):
    flash(request, _("Por seguridad, los administradores deben activar la verificación en dos pasos antes de continuar."),
          "error")
    return go("/account#dospasos")


def _error_page(request, code: int, title: str, msg: str, back: str, err_icon: str = "lock"):
    """La página de error con el menú y los estilos de siempre; si no se puede dibujar (base caída…), texto simple."""
    try:
        from .auth import current_user
        resp = render(request, "error.html", current_user(request), title=title, msg=msg, back=back, err_icon=err_icon)
        resp.status_code = code
        return resp
    except Exception:  # noqa: BLE001
        log.exception("No se pudo dibujar la página de error %s", code)
        return HTMLResponse(f"<h2>{html.escape(title)}</h2><p>{html.escape(msg)}</p><a href='{back}'>{_('Volver')}</a>", code)


@app.exception_handler(KeyMismatch)
async def _key_mismatch(request, _exc):
    return _error_page(request, 409, _('Estos datos se cifraron con otra clave'),
                       _('Algunas configuraciones o contraseñas guardadas se cifraron con un secret.key distinto del de este servidor (por ejemplo, al restaurar una copia sin su clave). Restaure el secret.key del servidor original para poder leerlas; el resto de OpenNCCM funciona con normalidad.'),
                       "javascript:history.back()", "alert")


@app.exception_handler(Forbidden)
async def _forbidden(request, _exc):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "forbidden", "detail": "El usuario del token no tiene permiso para esto"}, 403)
    return _error_page(request, 403, "403 — " + _('No tiene permisos para esta acción'), "", "/")


# --------------------------------------------------------------------------- login
_failed: dict[str, list[float]] = {}


ACCOUNT_LOCK_AFTER = 5          # intentos fallidos seguidos de una misma cuenta
ACCOUNT_LOCK_MINUTES = 15


@app.get("/login")
def login_form(request: Request):
    if request.session.pop("expired", None):
        flash(request, _("Su sesión se cerró por inactividad. Vuelva a ingresar."), "error")
    from .auth import remember_days
    return render(request, "login.html", None, ca_available=TLS_CA.is_file(), oidc=extauth.oidc_enabled(),
                  remember_days=remember_days(),
                  oidc_label=get_setting("oidc_button", "") or _("Entrar con Microsoft"), ldap=extauth.ldap_enabled())


def _finish_login(request: Request, db, user: User, addr: str):
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now()
    user.last_login_ip = addr
    db.commit()
    start_session(request, user)
    _failed.pop(addr, None)
    audit(user.username, "login", "", addr)


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    addr = ip(request)
    attempts = [t for t in _failed.get(addr, []) if time.time() - t < 900]
    if len(attempts) >= 10:
        flash(request, _("Demasiados intentos desde su dirección. Espere 15 minutos."), "error")
        return go("/login")
    username, password = form.get("username", "").strip(), form.get("password", "")
    request.state.remember = form.get("remember") == "on"  # «Recordarme» (auth.start_session)
    with SessionLocal() as db:
        user = db.scalars(select(User).where(User.username == username)).first()
        if user is None and "@" in username:  # cuentas de Azure / AD guardadas en minúsculas
            user = db.scalars(select(User).where(func.lower(User.username) == username.lower())).first()
        if (user is None or (user.auth_source or "local") == "ldap") and extauth.ldap_enabled() \
                and not (user and user.locked_until and user.locked_until > now()):
            return _login_ldap(request, db, user, username, password, addr, attempts)
        if user is None:
            dummy_verify(password)  # mismo tiempo de respuesta: no revela si el usuario existe
        elif (user.auth_source or "local") != "local":
            pass  # cuenta de un directorio externo: su contraseña local no sirve
        elif user.locked_until and user.locked_until > now():
            audit(username, "login_locked", "", addr)
            flash(request, _("La cuenta está bloqueada temporalmente por intentos fallidos. Inténtelo más tarde o pida a un administrador que la desbloquee."), "error")
            return go("/login")
        elif user.active and verify_password(password, user.password_hash):
            if needs_rehash(user.password_hash):  # contraseñas guardadas con un cifrado anterior
                user.password_hash = hash_password(password)
                db.commit()
            if user.totp_enabled:
                request.session.clear()
                request.session["pending_uid"] = user.id
                request.session["pending_at"] = int(time.time())
                request.session["pending_rem"] = int(bool(request.state.remember))  # se aplica tras el segundo paso
                return go("/login/2fa")
            _finish_login(request, db, user, addr)
            return go("/")
        elif user is not None:
            user.failed_logins = (user.failed_logins or 0) + 1
            if user.failed_logins >= ACCOUNT_LOCK_AFTER:
                user.locked_until = now() + timedelta(minutes=ACCOUNT_LOCK_MINUTES)
                user.failed_logins = 0
                services.add_event("warning", "Cuenta bloqueada",
                                   f"«{user.username}» bloqueada {ACCOUNT_LOCK_MINUTES} min tras {ACCOUNT_LOCK_AFTER} "
                                   f"intentos fallidos (último desde {addr}).")
            db.commit()
    attempts.append(time.time())
    _failed[addr] = attempts
    audit(username or "?", "login_failed", "", addr)
    flash(request, _("Usuario o contraseña incorrectos"), "error")
    return go("/login")


def _login_fail(request: Request, username: str, addr: str, attempts: list, msg: str | None = None):
    attempts.append(time.time())
    _failed[addr] = attempts
    audit(username or "?", "login_failed", "", addr)
    flash(request, msg or _("Usuario o contraseña incorrectos"), "error")
    return go("/login")


def _external_ok(request: Request, db, user: User, addr: str, source: str):
    """Tras validar en el directorio: segundo paso si el usuario lo tiene, o sesión directamente."""
    db.commit()  # primero se guarda la cuenta: la auditoría escribe con otra conexión (SQLite no admite dos a la vez)
    audit(user.username, f"login_{source}", "", addr)
    if user.totp_enabled:
        request.session.clear()
        request.session["pending_uid"] = user.id
        request.session["pending_at"] = int(time.time())
        request.session["pending_rem"] = int(bool(getattr(request.state, "remember", False)))
        return go("/login/2fa")
    _finish_login(request, db, user, addr)
    return go("/")


def _login_ldap(request: Request, db, user: User | None, username: str, password: str, addr: str, attempts: list):
    """Usuario y contraseña de Active Directory (cuentas que no son locales)."""
    try:
        ext = extauth.ldap_authenticate(username, password)
    except extauth.ExtAuthError as e:
        log.warning("Active Directory: %s", e)
        services.add_event("major", "Error de Active Directory", str(e))
        return _login_fail(request, username, addr, attempts,
                           _("No se pudo comprobar la cuenta en el directorio. Avise a un administrador."))
    if ext is None:
        if user is not None:
            user.failed_logins = (user.failed_logins or 0) + 1
            if user.failed_logins >= ACCOUNT_LOCK_AFTER:
                user.locked_until = now() + timedelta(minutes=ACCOUNT_LOCK_MINUTES)
                user.failed_logins = 0
            db.commit()
        else:
            dummy_verify(password)
        return _login_fail(request, username, addr, attempts)
    found, why = extauth.upsert_user(db, ext, "ldap")
    if found is None:
        db.rollback()
        return _login_fail(request, username, addr, attempts, {
            "norole": _("Su cuenta del directorio no pertenece a ningún grupo con acceso a OpenNCCM."),
            "inactive": _("Su cuenta está desactivada en OpenNCCM."),
            "local": _("Ya existe una cuenta local con ese nombre; ingrese con su contraseña de OpenNCCM.")}.get(why))
    return _external_ok(request, db, found, addr, "ldap")


def _redirect_uri(request: Request) -> str:
    """Dirección de vuelta que se registra en Azure: la de Ajustes o la de esta misma página (también tras nginx)."""
    fixed = get_setting("oidc_redirect", "")
    if fixed:
        return fixed
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}/login/oidc/callback"


@app.get("/login/oidc")
def login_oidc(request: Request):
    """«Entrar con Microsoft»: lleva al proveedor con state, nonce y PKCE."""
    if not extauth.oidc_enabled():
        return go("/login")
    try:
        url, pending = extauth.oidc_begin(extauth.oidc_settings(), _redirect_uri(request))
    except Exception as e:  # noqa: BLE001 — proveedor inaccesible o mal configurado
        log.warning("OpenID Connect: %s", e)
        flash(request, _("No se pudo contactar con el proveedor de identidad. Avise a un administrador."), "error")
        return go("/login")
    request.session["oidc"] = pending
    return RedirectResponse(url, status_code=303)


@app.get("/login/oidc/callback")
def login_oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    addr = ip(request)
    pending = request.session.pop("oidc", None)
    if error:
        audit("?", "login_oidc_failed", error[:60], addr)
        flash(request, _f("El proveedor de identidad no permitió el ingreso: {0}", (error_description or error)[:200]), "error")
        return go("/login")
    if not pending or not code or not secrets.compare_digest(state, pending.get("state", "")) \
            or time.time() - pending.get("at", 0) > 600:
        flash(request, _("El inicio de sesión caducó o no es válido. Inténtelo de nuevo."), "error")
        return go("/login")
    try:
        ext = extauth.oidc_finish(extauth.oidc_settings(), _redirect_uri(request), code, pending)
    except Exception as e:  # noqa: BLE001 — token inválido, proveedor caído, etc.
        log.warning("OpenID Connect: %s", e)
        audit("?", "login_oidc_failed", str(e)[:120], addr)
        flash(request, _("No se pudo validar el inicio de sesión con el proveedor de identidad."), "error")
        return go("/login")
    with SessionLocal() as db:
        found, why = extauth.upsert_user(db, ext, "oidc")
        if found is None:
            db.rollback()
            audit(ext.username, "login_oidc_denied", why, addr)
            flash(request, {"norole": _("Su cuenta no pertenece a ningún grupo con acceso a OpenNCCM."),
                            "inactive": _("Su cuenta está desactivada en OpenNCCM."),
                            "local": _("Ya existe una cuenta local con ese nombre; ingrese con su contraseña de OpenNCCM.")
                            }.get(why, _("No se pudo iniciar sesión.")), "error")
            return go("/login")
        return _external_ok(request, db, found, addr, "oidc")


@app.get("/login/2fa")
def login_2fa_form(request: Request):
    if not request.session.get("pending_uid"):
        return go("/login")
    return render(request, "login_2fa.html", None)


@app.post("/login/2fa")
async def login_2fa(request: Request):
    form = await request.form()
    addr = ip(request)
    uid, started = request.session.get("pending_uid"), request.session.get("pending_at", 0)
    if not uid or time.time() - started > 300:
        request.session.clear()
        flash(request, _("Tiempo agotado. Ingrese de nuevo."), "error")
        return go("/login")
    with SessionLocal() as db:
        user = db.get(User, uid)
        if user and user.active and services_totp_verify(user, form.get("code", "")):
            _finish_login(request, db, user, addr)
            return go("/")
    tries = request.session.get("pending_tries", 0) + 1
    request.session["pending_tries"] = tries
    audit(user.username if user else "?", "login_2fa_failed", "", addr)
    if tries >= 5:
        request.session.clear()
        flash(request, _("Demasiados códigos incorrectos. Ingrese de nuevo."), "error")
        return go("/login")
    flash(request, _("Código incorrecto. Use el código de 6 dígitos que muestra su app de autenticación."), "error")
    return go("/login/2fa")


def services_totp_verify(user: User, code: str) -> bool:
    from .security import totp_verify
    return totp_verify(user, code)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return go("/login")


@app.get("/account")
def account(request: Request):
    user = require(request)
    from .db import ApiToken
    with SessionLocal() as db:
        tokens = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.id.desc())).all()
    new_token = request.session.pop("new_token", None)  # se muestra una sola vez
    return render(request, "account.html", user, themes=THEMES, accents=ACCENTS, tokens=tokens, new_token=new_token,
                  base_url=str(request.base_url).rstrip("/"))


@app.post("/account/tokens")
async def account_token_new(request: Request):
    """Token de API personal: se muestra una vez; se guarda solo su hash."""
    user = require(request)
    if getattr(request.state, "api_token", False):
        raise Forbidden()  # un token no crea otros tokens
    import hashlib

    from .db import ApiToken
    form = await request.form()
    name = (form.get("name") or "").strip()[:64] or _("Sin nombre")
    days = int(form.get("days") or 0) if str(form.get("days") or "0").isdigit() else 0
    token = "ncm_" + secrets.token_urlsafe(32)
    with SessionLocal() as db:
        db.add(ApiToken(user_id=user.id, name=name, prefix=token[:12], token_hash=hashlib.sha256(token.encode()).hexdigest(),
                        expires_at=now() + timedelta(days=days) if days in (30, 90, 365) else None))
        db.commit()
    request.session["new_token"] = token
    log_action(request, user, "api_token_create", name)
    return go("/account#api")


@app.post("/account/tokens/{tid}/delete")
def account_token_delete(request: Request, tid: int):
    user = require(request)
    from .db import ApiToken
    with SessionLocal() as db:
        tok = db.get(ApiToken, tid)
        if tok is None or tok.user_id != user.id:
            raise Forbidden()
        name = tok.name
        db.delete(tok)
        db.commit()
    log_action(request, user, "api_token_delete", name)
    flash(request, _f("Token «{0}» revocado", name))
    return go("/account#api")


@app.post("/account")
async def account_save(request: Request):
    user = require(request)
    form = await request.form()
    with SessionLocal() as db:
        u = db.get(User, user.id)
        if (u.auth_source or "local") != "local":
            flash(request, _("Su contraseña se administra en el directorio de su organización."), "error")
            return go("/account")
        if not verify_password(form.get("current", ""), u.password_hash):
            flash(request, _("La contraseña actual no es correcta."), "error")
            return go("/account")
        problem = password_problem(form.get("new", ""), u.username)
        if problem:
            flash(request, problem, "error")
            return go("/account")
        if form.get("new") != form.get("new2", form.get("new")):
            flash(request, _("La nueva contraseña y su confirmación no coinciden."), "error")
            return go("/account")
        u.password_hash = hash_password(form["new"])
        u.session_version = (u.session_version or 0) + 1  # cierra sus sesiones abiertas en otros equipos
        db.commit()
        start_session(request, u)  # esta sesión sigue abierta
    log_action(request, user, "password_change")
    flash(request, _("Contraseña actualizada. Úsela la próxima vez que ingrese."))
    return go("/account")


THEMES = {"auto": N_("Automático (según el sistema)"), "claro": N_("Claro"), "oscuro": N_("Sala de control (oscuro)"),
          "contraste": N_("Alto contraste")}
ACCENTS = {"cobalto": N_("Cobalto"), "bosque": N_("Bosque"), "arena": N_("Arena"), "lavanda": N_("Lavanda"),
           "oceano": N_("Océano"), "atardecer": N_("Atardecer"), "grafito": N_("Grafito")}


@app.get("/lang/{code}")
def set_language(request: Request, code: str, next: str = "/"):
    """Cambia el idioma de la interfaz (y lo guarda en el usuario si hay sesión)."""
    if code not in LANGS:
        return go("/")
    request.session["lang"] = code
    uid = request.session.get("uid")
    if uid:
        with SessionLocal() as db:
            u = db.get(User, uid)
            if u:
                u.lang = code
                db.commit()
    # solo rutas locales: evita redirecciones a otros sitios
    return go(next if next.startswith("/") and not next.startswith("//") else "/")


@app.post("/account/theme")
async def account_theme(request: Request):
    user = require(request)
    form = await request.form()
    old = form.get("theme")
    from .db import OLD_THEMES
    theme, accent = OLD_THEMES.get(old, (old, form.get("accent")))  # acepta también los nombres antiguos
    with SessionLocal() as db:
        u = db.get(User, user.id)
        if old or "theme" in form:  # el selector de la barra superior puede cambiar solo el acento
            u.theme = theme if theme in THEMES else "auto"
        if accent or "accent" in form:
            u.accent = accent if accent in ACCENTS else None
        if form.get("density") in ("comfy", "compact"):
            u.density = form.get("density")
        db.commit()
        theme = u.theme
    if form.get("quiet"):  # cambio al instante desde la barra superior o Mi cuenta: sin aviso ni redirección
        return Response(status_code=204)
    flash(request, _f("Tema «{0}» aplicado.", _(THEMES[theme])))
    nxt = form.get("next") or "/account"
    return go(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/account")


# --------------------------------------------------------------------------- panel
@app.get("/")
def dashboard(request: Request):
    user = require(request)
    scope = device_scope(user)

    retired: set[int] = set()

    def scoped(stmt, col):
        if retired:  # los retirados no cuentan en el panel (cambios, cumplimiento, alarmas, CVE, eventos)
            stmt = stmt.where(col.not_in(retired))
        return stmt if scope is None else stmt.where(col.in_(scope))
    with SessionLocal() as db:
        retired.update(db.scalars(select(Device.id).where(Device.retired_at.is_not(None))))
        cnt = lambda *w: db.scalar(scoped(select(func.count(Device.id)).where(Device.retired_at.is_(None), *w), Device.id)) or 0  # noqa: E731
        total, ok = cnt(), cnt(Device.last_status == "ok")
        err, conflicts = cnt(Device.last_status == "error"), cnt(Device.startup_conflict.is_(True))
        drift = cnt(Device.baseline_drift.is_(True))
        since = now() - timedelta(hours=24)
        changes24 = db.scalar(scoped(select(func.count(ConfigVersion.id)).where(
            ConfigVersion.created_at >= since, ConfigVersion.kind == "running"), ConfigVersion.device_id)) or 0
        cpass = db.scalar(scoped(select(func.count(ComplianceResult.id)).where(ComplianceResult.passed.is_(True)),
                                 ComplianceResult.device_id)) or 0
        cfail = db.scalar(scoped(select(func.count(ComplianceResult.id)).where(ComplianceResult.passed.is_(False)),
                                 ComplianceResult.device_id)) or 0
        alarms = db.scalar(scoped(select(func.count(Event.id)).where(Event.acknowledged.is_(False),
                                                                     Event.severity != "info"), Event.device_id)) or 0
        vcrit = db.scalar(scoped(select(func.count(func.distinct(Vulnerability.device_id))).where(
            Vulnerability.severity.in_(["CRITICAL", "HIGH"])), Vulnerability.device_id)) or 0
        pending = db.scalar(select(func.count(ChangeRequest.id)).where(ChangeRequest.status == "pending")) or 0
        events = db.scalars(scoped(select(Event), Event.device_id).order_by(Event.id.desc()).limit(10)).all()
        # las 10 más recientes por fecha (el índice tipo + fecha las da directo) y sin su texto: ordenar todas por id y
        # leerlas enteras tardaba con miles de equipos (prueba de carga, 2.44)
        recent = db.scalars(scoped(select(ConfigVersion).where(ConfigVersion.kind == "running"), ConfigVersion.device_id)
                            .options(defer(ConfigVersion.content_enc))
                            .order_by(ConfigVersion.created_at.desc(), ConfigVersion.id.desc()).limit(10)).all()
        for v in recent:
            v.device.name  # carga la relación antes de cerrar la sesión
        for e in events:
            e.device.name if e.device else None  # carga la relación antes de cerrar la sesión
        # indicadores del panel «Señal»: nombres de los equipos afectados y tendencia de equipos (8 semanas)
        devs = db.execute(scoped(select(Device.id, Device.name, Device.last_status, Device.last_backup_at, Device.baseline_drift,
                                        Device.startup_conflict, Device.group_id).where(Device.retired_at.is_(None)),
                                 Device.id).order_by(Device.name)).all()
        week_ago = now() - timedelta(days=7)
        # fecha de alta de cada equipo = la de su primera versión respaldada
        # (el filtro por tipo, que no cambia el resultado, hace que la base use el índice tipo + fecha: sin él recorría
        # la tabla de copias con su texto y tardaba más de un segundo con 5.000 equipos; prueba de carga, 2.44)
        first = dict(db.execute(select(ConfigVersion.device_id, func.min(ConfigVersion.created_at))
                                .where(ConfigVersion.kind.in_(["running", "startup"]))
                                .group_by(ConfigVersion.device_id)).all())
        added = [first.get(d.id) for d in devs]
        new_week = sum(1 for a in added if a and a >= week_ago)
        cuts = [now() - timedelta(weeks=w) for w in range(7, -1, -1)]  # una vez (no por cada equipo)
        added = [a for a in added if a]
        dev_trend = [sum(1 for a in added if a <= c) for c in cuts]
        backed24 = sum(1 for d in devs if d.last_status == "ok" and d.last_backup_at and d.last_backup_at >= since)
        names = lambda ds: ", ".join(d.name for d in ds[:2]) + (f" +{len(ds) - 2}" if len(ds) > 2 else "")  # noqa: E731
        err_names = names([d for d in devs if d.last_status == "error"])
        drift_names = names([d for d in devs if d.baseline_drift])
        conflict_names = names([d for d in devs if d.startup_conflict])
        oldest = db.scalar(select(ChangeRequest.created_at).where(ChangeRequest.status == "pending")
                           .order_by(ChangeRequest.created_at).limit(1))
        crit_cves = db.scalar(scoped(select(func.count(Vulnerability.id)).where(Vulnerability.severity == "CRITICAL"),
                                     Vulnerability.device_id)) or 0
    from . import eol as eol_mod, health
    eol_rows = eol_mod.light(scope)  # una sola vez para el panel, la salud de la red y los indicadores
    data = reports.analytics(scope, 30, eol_rows)
    unsupported = [(d, e) for d, e, st in eol_rows if st in ("sin_soporte", "fin_mantenimiento")]
    comp = round(100 * cpass / (cpass + cfail)) if (cpass + cfail) else None
    server = _server_panel() if perms.has(user, "settings") else None
    days = data["per_day"]
    peak = max(days, key=lambda dv: dv[1]) if days else ("", 0)
    vend = {}
    for v in recent:
        vend[v.device_id] = v.device.device_type
    return render(request, "dashboard.html", user, total=total, ok=ok, err=err, conflicts=conflicts,
                  changes24=changes24, comp=comp, alarms=alarms, vcrit=vcrit, pending=pending, drift=drift,
                  events=events, recent=recent, h=health.summary(scope, perms.has(user, "settings"), server, eol_rows),
                  new_week=new_week, dev_trend=dev_trend, backed24=backed24, err_names=err_names,
                  drift_names=drift_names, conflict_names=conflict_names, unsupported=unsupported, oldest=oldest,
                  crit_cves=crit_cves, days=days, peak=peak, vend=vend, groups_n=len({d.group_id for d in devs if d.group_id}))


def _server_panel() -> dict:
    """Rendimiento del servidor de OpenNCCM para el panel (solo administradores)."""
    from datetime import datetime

    from . import charts, metrics
    snap = metrics.snapshot()
    buckets: dict[int, list] = {}
    for ts, cpu, mem in snap["history"]:  # promedio cada 5 minutos
        buckets.setdefault(ts // 300, []).append((cpu, mem))
    cpu_pts, mem_pts = [], []
    for key in sorted(buckets):
        label = datetime.fromtimestamp(key * 300).strftime("%H:%M")
        vals = buckets[key]
        cpu_pts.append((label, sum(v[0] for v in vals) / len(vals)))
        mem_pts.append((label, sum(v[1] for v in vals) / len(vals)))
    hb = metrics.human_bytes
    return {
        "snap": snap, "uptime": metrics.human_uptime(snap["uptime"]),
        "load": " / ".join(f"{x:.2f}" for x in snap["load"]) if snap["load"] else "—",
        "cpu_chart": charts.line(cpu_pts, "%", title=_("Uso de CPU")),
        "mem_chart": charts.line(mem_pts, "%", title=_("Uso de memoria RAM")),
        "mem_meter": charts.meter(snap["mem_used"], snap["mem_total"], _("Memoria RAM"),
                                  _f("{0} usados de {1} · {2} libres", hb(snap['mem_used']), hb(snap['mem_total']),
                                     hb(snap['mem_total'] - snap['mem_used']))),
        "disk_meter": charts.meter(snap["disk_used"], snap["disk_total"], _("Disco"),
                                   _f("{0} usados de {1} · {2} libres ({3})", hb(snap['disk_used']),
                                      hb(snap['disk_total']), hb(snap['disk_free']), snap['disk_path'])),
        "swap_meter": charts.meter(snap["swap_used"], snap["swap_total"], _("Memoria de intercambio (swap)"),
                                   _f("{0} usados de {1}", hb(snap['swap_used']), hb(snap['swap_total'])))
        if snap["swap_total"] else "",
        "data_size": hb(snap["data_size"]), "app_rss": hb(snap["app_rss"]),
        "cpu_vals": [v for _l, v in cpu_pts], "mem_vals": [v for _l, v in mem_pts],
        "space": [(_("Disco"), _f("{0} de {1} · {2} libres", hb(snap["disk_used"]), hb(snap["disk_total"]),
                                  hb(snap["disk_free"])), snap["disk_pct"]),
                  (_("Memoria RAM"), _f("{0} de {1}", hb(snap["mem_used"]), hb(snap["mem_total"])), snap["mem_pct"])]
                 + ([(_("Swap"), _f("{0} de {1}", hb(snap["swap_used"]), hb(snap["swap_total"])),
                      100 * snap["swap_used"] / snap["swap_total"])] if snap["swap_total"] else []),
    }


# --------------------------------------------------------------------------- dispositivos
# columnas con textos grandes que las listas de equipos no muestran (se leen solo en la ficha del equipo)
LIST_DEFER = (Device.inventory_raw_enc, Device.neighbors, Device.ports, Device.port_seen, Device.license_enc,
              Device.fxi_key_enc, Device.mtb_key_enc, Device.mtb_perm, Device.custom_backup_cmd, Device.notes, Device.retired_note)


# Dispositivos: hasta BIG_LIST equipos la lista va entera y se pagina en el navegador (filtro al escribir); con más, se
# pagina en el servidor (?per=&page=), porque dibujar miles de filas tarda segundos y pesa megas (prueba de carga, 2.44)
BIG_LIST = 400


@app.get("/devices")
def devices(request: Request, q: str = "", group: int = 0, status: str = "", brand: str = "", node: int = 0, assign: int = 0,
            page: int = 1, per: int = 15):
    user = require(request)
    with SessionLocal() as db:
        # la lista no usa los textos grandes de cada equipo (inventario, vecinos, puertos, licencia): no se leen
        stmt = select(Device).where(Device.retired_at.is_(None)).order_by(Device.name)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(or_(Device.name.ilike(like), Device.host.ilike(like), Device.model.ilike(like),
                                  Device.serial.ilike(like), Device.os_version.ilike(like),
                                  Device.location.ilike(like)))
        if group:
            stmt = stmt.where(Device.group_id == group)
        if node:
            stmt = stmt.where(Device.node_id == node)
        from . import eol as eol_mod
        scope0 = device_scope(user)
        unsupported = {d.id for d, _e, st in eol_mod.light(scope0) if st in ("sin_soporte", "fin_mantenimiento")}
        if status == "conflict":
            stmt = stmt.where(Device.startup_conflict.is_(True))
        elif status == "eol":
            stmt = stmt.where(Device.id.in_(unsupported or {0}))
        elif status == "drift":
            stmt = stmt.where(Device.baseline_drift.is_(True))
        elif status:
            stmt = stmt.where(Device.last_status == status)
        scope = device_scope(user)
        if scope is not None:
            stmt = stmt.where(Device.id.in_(scope))
        # primero solo id y tipo de todos (marcas, recuentos y páginas); los objetos enteros, solo de los que se muestran:
        # con miles de equipos, crear todos para dibujar 15 era lo lento (prueba de carga, 2.44)
        devs = db.execute(stmt.with_only_columns(Device.id, Device.device_type)).all()
        from . import vendorlogos
        # marcas de los equipos de la lista (con los demás filtros, sin el de marca), de la que más tiene a la que menos
        bcount: dict[str, int] = {}
        for d in devs:
            k = vendorlogos.key(d.device_type)
            bcount[k] = bcount.get(k, 0) + 1
        brands = sorted(bcount.items(), key=lambda kv: (-kv[1], vendorlogos.name(kv[0]).lower()))
        brand = brand if brand in vendorlogos.BRANDS else ""
        if brand:
            devs = [d for d in devs if vendorlogos.key(d.device_type) == brand]
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        from .db import NetNode
        net_nodes = db.scalars(select(NetNode).order_by(NetNode.name)).all()
        # recuentos de los chips de estado (sobre los equipos visibles, sin el filtro de estado)
        base = select(Device.id, Device.last_status, Device.startup_conflict, Device.baseline_drift, Device.last_backup_at,
                      Device.group_id).where(Device.retired_at.is_(None))
        if scope is not None:
            base = base.where(Device.id.in_(scope))
        if group:
            base = base.where(Device.group_id == group)
        every = db.execute(base).all()
        counts = {"": len(every), "ok": sum(d.last_status == "ok" for d in every),
                  "error": sum(d.last_status == "error" for d in every),
                  "pending": sum(d.last_status == "pending" for d in every),
                  "conflict": sum(bool(d.startup_conflict) for d in every), "drift": sum(bool(d.baseline_drift) for d in every),
                  "eol": sum(d.id in unsupported for d in every)}
        # origen del último respaldo de cada equipo (manual, programado, syslog, push) y último respaldo global
        shown = len(devs)
        paged = shown > BIG_LIST
        per = per if per in (15, 25, 50, 100) else 15
        pages = max(1, -(-shown // per))
        page = min(max(page, 1), pages)
        if paged:
            devs = devs[(page - 1) * per:page * per]
        want = [d.id for d in devs]
        objs = {d.id: d for d in db.scalars(select(Device).where(Device.id.in_(want or [0]))
                                            .options(selectinload(Device.group), *(defer(c) for c in LIST_DEFER)))}
        devs = [objs[i] for i in want if i in objs]
        latest_ids = select(func.max(ConfigVersion.id)).group_by(ConfigVersion.device_id)
        if paged:
            latest_ids = latest_ids.where(ConfigVersion.device_id.in_([d.id for d in devs]))
        src = dict(db.execute(select(ConfigVersion.device_id, ConfigVersion.trigger)
                              .where(ConfigVersion.id.in_(latest_ids))).all())
        last_global = max((d.last_backup_at for d in every if d.last_backup_at), default=None)
        n_groups = len({d.group_id for d in every if d.group_id})
    from .console import console_allowed
    from . import retire as _ret
    return render(request, "devices.html", user, devices=devs, groups=groups, q=q, group=group, status=status,
                  retired_n=_ret.retired_count(user), retired_hits=_ret.retired_hits(user, q),
                  brand=brand, brands=brands, brand_names={k: vendorlogos.name(k) for k in vendorlogos.BRANDS}, counts=counts,
                  node=node, assign=assign if perms.has(user, "devices") else 0, net_nodes=net_nodes,
                  node_names={n.id: n.name for n in net_nodes}, can_console=console_allowed(user), src=src, last_global=last_global, n_groups=n_groups,
                  paged=paged, page=page, pages=pages, per=per, shown=shown)


@app.post("/devices/bulk")
async def devices_bulk(request: Request):
    """Acciones sobre los equipos seleccionados en la lista: respaldar, auditar, mover a un grupo, activar o desactivar."""
    form = await request.form()
    action = form.get("action", "")
    user = require(request)
    need = {"backup": "backup", "audit": "audit", "cve": "audit"}.get(action, "devices")  # mover, nodo, activar…
    if not perms.has(user, need):
        raise Forbidden()
    ids = filter_ids(user, [int(i) for i in form.getlist("ids") if str(i).isdigit()])
    back = form.get("next") or "/devices"
    back = back if back.startswith("/") and not back.startswith("//") else "/devices"
    if not ids:
        flash(request, _("Seleccione al menos un dispositivo"), "error")
        return go(back)
    if action == "backup":  # el mismo progreso que «Respaldar todos» (app/bulkbackup.py)
        from . import bulkbackup
        if not bulkbackup.start_selected(user, ids, request):
            flash(request, _("Ya hay un respaldo en curso"), "error")
    elif action == "audit":
        def _audit():
            for i in ids:
                services.run_compliance(i)
        services.jobs.submit(_audit)
        log_action(request, user, "compliance_selected", f"{ids}")
        flash(request, _f("Auditoría de cumplimiento lanzada para {0} equipos", len(ids)))
    elif action == "cve":
        services.jobs.submit(services.scan_cves_many, ids)
        log_action(request, user, "cve_selected", f"{ids}")
        flash(request, _f("Búsqueda de CVE lanzada para {0} equipos", len(ids)))
    elif action == "delete":  # eliminar los elegidos, con sus versiones (como «Eliminar equipo» en la ficha)
        with SessionLocal() as db:
            devs = list(db.scalars(select(Device).where(Device.id.in_(ids))))
            names = [d.name for d in devs]
            for d in devs:
                db.delete(d)
            db.commit()
        log_action(request, user, "devices_delete", ", ".join(names) or "-")
        flash(request, _("Dispositivo eliminado") if len(names) == 1 else _f("{0} equipos eliminados", len(names)))
        return go("/devices")
    elif action in ("enable", "disable"):  # desactivado = aislado: OpenNCCM no se conecta con el equipo por ninguna vía
        on = action == "enable"
        with SessionLocal() as db:
            devs = [d for d in db.scalars(select(Device).where(Device.id.in_(ids), Device.retired_at.is_(None))) if d.enabled != on]
            for d in devs:
                d.enabled = on
            db.commit()
            names = [d.name for d in devs]
        log_action(request, user, "devices_enable" if on else "devices_disable", ", ".join(names) or "-")
        if not names:
            flash(request, _("Los equipos elegidos ya estaban activados") if on else _("Los equipos elegidos ya estaban desactivados"))
        elif on:
            flash(request, _f("{0} equipos activados: vuelven a respaldarse y a aceptar consola, comandos y cambios", len(names)))
        else:
            flash(request, _f("{0} equipos desactivados: OpenNCCM ya no se conecta con ellos", len(names)))
    elif action == "move":
        gid = int(form.get("group_id") or 0) or None
        with SessionLocal() as db:
            if gid and db.get(DeviceGroup, gid) is None:
                flash(request, _("El grupo no existe"), "error")
                return go(back)
            for d in db.scalars(select(Device).where(Device.id.in_(ids))):
                d.group_id = gid
            db.commit()
        log_action(request, user, "devices_move", f"{ids} -> grupo {gid}")
        flash(request, _f("{0} equipos movidos de grupo", len(ids)))
    elif action == "node":  # asignar los equipos a un nodo (o dejarlos sin nodo)
        from .db import NetNode
        nid = int(form.get("node_id") or 0) or None
        with SessionLocal() as db:
            nd = db.get(NetNode, nid) if nid else None
            if nid and nd is None:
                flash(request, _("El nodo no existe"), "error")
                return go(back)
            for d in db.scalars(select(Device).where(Device.id.in_(ids))):
                d.node_id = nid
            db.commit()
            name = nd.name if nd else ""
        log_action(request, user, "devices_node", f"{ids} -> nodo {nid}")
        flash(request, _f("{0} equipos asignados a «{1}»", len(ids), name) if nid else _f("{0} equipos quedaron sin nodo", len(ids)))
        if nid and "assign=" in back:
            return go(f"/topology?node={nid}")
    else:
        flash(request, _("Acción desconocida"), "error")
    return go(back)


def _device_form_ctx(db):
    from .rollback import rollback_supported
    from .db import NetNode
    return {"groups": db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all(),
            "nodes": db.scalars(select(NetNode).order_by(NetNode.name)).all(),
            "credentials": db.scalars(select(Credential).order_by(Credential.name)).all(),
            "no_rollback": sorted(k for k, p in PROFILE_MAP.items() if not rollback_supported(p))}


@app.get("/devices/new")
def device_new(request: Request, name: str = "", host: str = ""):
    user = require(request, "admin")
    with SessionLocal() as db:
        return render(request, "device_form.html", user, device=None, prefill={"name": name[:128], "host": host[:255]},
                      **_device_form_ctx(db))


@app.get("/devices/{dev_id}/edit")
def device_edit(request: Request, dev_id: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        if dev is not None and dev.retired_at is not None:
            flash(request, _("El equipo está retirado: reincorpóralo para editarlo."), "error")
            return go(f"/devices/{dev_id}")
        return render(request, "device_form.html", user, device=dev, **_device_form_ctx(db))


def _apply_device_form(dev: Device, form):
    dev.name = form["name"].strip()
    dev.host = form["host"].strip()
    dev.device_type = form["device_type"]
    dev.protocol = form.get("protocol", "ssh")
    dev.port = int(form.get("port") or (23 if dev.protocol == "telnet" else 22))
    if dev.device_type in services.HTTP_ONLY:  # SwitchOS: solo HTTP
        dev.protocol = "http"
        dev.port = 80 if dev.port in (22, 23) else dev.port
    dev.credential_id = int(form["credential_id"]) if form.get("credential_id") else None
    dev.group_id = int(form["group_id"]) if form.get("group_id") else None
    if "node_id" in form:  # formularios sin el campo (importar…) no lo tocan
        dev.node_id = int(form["node_id"]) if (form.get("node_id") or "").isdigit() else None
    if "map_role" in form:  # tipo en el mapa corregido a mano (vacío: el automático)
        from .topology import MAP_ROLES
        dev.map_role = form["map_role"] if form["map_role"] in MAP_ROLES else None
    dev.location = form.get("location") or None
    dev.notes = form.get("notes") or None
    dev.enabled = form.get("enabled") == "on"
    from .rollback import rollback_supported
    # solo en plataformas que se pueden revertir por comandos con seguridad
    dev.auto_rollback = form.get("auto_rollback") == "on" and rollback_supported(get_profile(dev.device_type))
    if "autofix_allowed" in form:  # sin el campo (API, versiones anteriores): se deja como estaba
        dev.autofix_allowed = form.get("autofix_allowed") == "1"
    dev.custom_backup_cmd = (form.get("custom_backup_cmd") or "").strip() or None
    web = (form.get("web_url") or "").strip()
    if web and not web.lower().startswith(("http://", "https://")):
        web = "https://" + web
    dev.web_url = web[:255] or None
    dev.web_enabled = form.get("web_enabled", "1") != "0"  # sin el campo (API, versiones anteriores): sí


@app.post("/devices/new")
@app.post("/devices/{dev_id}/edit")
async def device_save(request: Request, dev_id: int | None = None):
    user = require(request, "admin")
    form = await request.form()
    with SessionLocal() as db:
        dev = db.get(Device, dev_id) if dev_id else Device()
        if dev is None:
            return go("/devices")
        if dev.retired_at is not None:  # un retirado no se edita: se reincorpora (no puede recuperar la IP ni activarse así)
            flash(request, _("El equipo está retirado: reincorpóralo para editarlo."), "error")
            return go(f"/devices/{dev_id}")
        _apply_device_form(dev, form)
        new_group = (form.get("new_group") or "").strip()[:100]
        if new_group:  # crear el grupo desde el propio formulario (o reutilizar uno con ese nombre)
            g = next((x for x in db.scalars(select(DeviceGroup)) if x.name.lower() == new_group.lower()), None)
            if g is None:
                g = DeviceGroup(name=new_group)
                db.add(g)
                db.flush()
            dev.group_id = g.id
        new_node = (form.get("new_node") or "").strip()[:100]
        if new_node:  # escribir un nodo nuevo desde el propio formulario (o reutilizar uno con ese nombre)
            from .db import NetNode
            nd = next((x for x in db.scalars(select(NetNode)) if x.name.lower() == new_node.lower()), None)
            if nd is None:
                nd = NetNode(name=new_node)
                db.add(nd)
                db.flush()
            dev.node_id = nd.id
        if not dev_id:
            db.add(dev)
        try:
            db.commit()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            flash(request, _f("No se pudo guardar: {0} (¿nombre duplicado?)", e.__class__.__name__), "error")
            return go("/devices/new" if not dev_id else f"/devices/{dev_id}/edit")
        log_action(request, user, "device_save", f"{dev.name} {dev.host} {dev.device_type}")
        new_id = dev.id
    flash(request, _("Dispositivo guardado"))
    if not dev_id:
        services.pool.submit(services.backup_device, new_id, "manual", user.username)
        flash(request, _("Se lanzó el primer respaldo en segundo plano"))
    return go(f"/devices/{new_id}")


@app.post("/devices/{dev_id}/delete")
def device_delete(request: Request, dev_id: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        if dev:
            name = dev.name
            db.delete(dev)
            db.commit()
            log_action(request, user, "device_delete", name)
    flash(request, _("Dispositivo eliminado"))
    return go("/devices")


@app.get("/devices/import")
def device_import_form(request: Request):
    """Importación CSV (se abre en un panel lateral desde «Agregar»), con vista previa en el navegador."""
    user = require(request, "admin")
    with SessionLocal() as db:
        creds = [c.name for c in db.scalars(select(Credential).order_by(Credential.name))]
        groups = [g.name for g in db.scalars(select(DeviceGroup).order_by(DeviceGroup.name))]
    return render(request, "devices_import.html", user, creds=creds, groups=groups, types=sorted(PROFILE_MAP))


@app.post("/devices/import")
async def device_import(request: Request):
    """CSV: name,host,device_type,credential,group,port,protocol,location"""
    user = require(request, "admin")
    form = await request.form()
    raw = (await form["file"].read()).decode("utf-8-sig")
    created, errors = 0, []
    with SessionLocal() as db:
        creds = {c.name: c.id for c in db.scalars(select(Credential))}
        groups = {g.name: g.id for g in db.scalars(select(DeviceGroup))}
        seen = set()
        for i, row in enumerate(csv.DictReader(io.StringIO(raw)), start=2):
            try:
                # las mismas comprobaciones que la vista previa (devices_import.html): una fila con error se omite entera
                row = {(k or "").strip(): (v or "").strip() for k, v in row.items() if isinstance(v, str) or v is None}
                for k in ("name", "host", "device_type"):
                    if not row.get(k):
                        raise ValueError(f"falta {k}")
                if row["device_type"] not in PROFILE_MAP:
                    raise ValueError(f"device_type desconocido '{row['device_type']}'")
                if row.get("credential") and row["credential"] not in creds:
                    raise ValueError(f"la credencial '{row['credential']}' no existe")
                if (row.get("protocol") or "ssh") not in ("ssh", "telnet"):
                    raise ValueError(f"protocolo inválido '{row['protocol']}' (ssh o telnet)")
                if row.get("port") and not re.fullmatch(r"\d{1,5}", row["port"]):
                    raise ValueError("puerto inválido")
                if row["name"] in seen:
                    raise ValueError(f"nombre repetido '{row['name']}'")
                seen.add(row["name"])
                gname = (row.get("group") or "").strip()
                if gname and gname not in groups:
                    g = DeviceGroup(name=gname)
                    db.add(g)
                    db.flush()
                    groups[gname] = g.id
                proto = (row.get("protocol") or "ssh").strip()
                db.add(Device(name=row["name"].strip(), host=row["host"].strip(), device_type=row["device_type"],
                              credential_id=creds.get((row.get("credential") or "").strip()),
                              group_id=groups.get(gname), protocol=proto,
                              port=int(row.get("port") or (23 if proto == "telnet" else 22)),
                              location=row.get("location") or None))
                db.commit()
                created += 1
            except Exception as e:  # noqa: BLE001
                db.rollback()  # solo descarta esta fila: las anteriores ya están confirmadas
                groups = {g.name: g.id for g in db.scalars(select(DeviceGroup))}
                errors.append(f"línea {i}: {str(e).splitlines()[0][:200]}")
    log_action(request, user, "device_import", f"{created} creados")
    flash(request, _f("{0} dispositivos importados", created))
    for e in errors[:10]:
        flash(request, e, "error")
    return go("/devices")


# Importar desde Zabbix: «Conectar» lee los hosts y muestra la vista previa; la lista queda en memoria (el servicio usa un
# solo proceso) 30 min para «Importar», que solo envía qué filas y con qué plataforma. El token o la contraseña de Zabbix
# no se guardan; la dirección sí, para la próxima vez.
_ZBX: dict[str, dict] = {}


def _zbx_form(request: Request, user, error: str = "", **values):
    with SessionLocal() as db:
        creds = db.scalars(select(Credential).order_by(Credential.name)).all()
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        creds = [(c.id, c.name) for c in creds]
        groups = [(g.id, g.name) for g in groups]
    values.setdefault("url", get_setting("zabbix_url", ""))
    values.setdefault("verify", get_setting("zabbix_verify", "1") == "1")
    return render(request, "devices_zabbix.html", user, error=error, creds=creds, groups=groups,
                  labels={k: p.label for k, p in sorted(PROFILE_MAP.items(), key=lambda kv: kv[1].label.lower())},
                  **values)


@app.get("/devices/import/zabbix")
def device_zabbix_form(request: Request):
    user = require(request, "admin")
    return _zbx_form(request, user)


@app.post("/devices/import/zabbix")
async def device_zabbix_connect(request: Request):
    """Conecta con Zabbix y muestra sus hosts: los que ya existen en OpenNCCM (mismo nombre o dirección) se marcan."""
    user = require(request, "admin")
    form = await request.form()
    url, verify = (form.get("url") or "").strip(), form.get("verify") == "on"
    mode, username = form.get("auth") or "token", (form.get("username") or "").strip()
    if not url:
        return _zbx_form(request, user, _("Escribe la dirección de Zabbix."), url=url, verify=verify, mode=mode,
                         username=username)
    from . import zabbix
    cli = zabbix.Client(url, verify=verify)
    try:
        if mode == "user":
            cli.connect(username=username, password=form.get("password") or "")
        else:
            cli.connect(token=form.get("token") or "")
        hosts = cli.hosts()
    except zabbix.ZabbixError as e:
        return _zbx_form(request, user, str(e), url=url, verify=verify, mode=mode, username=username)
    finally:
        cli.close()
    set_setting("zabbix_url", url)
    set_setting("zabbix_verify", "1" if verify else "0")
    rows = zabbix.rows(hosts)
    with SessionLocal() as db:
        names = {n.lower() for n in db.scalars(select(Device.name))}
        addrs = {h.lower() for h in db.scalars(select(Device.host))}
    seen = set()
    for r in rows:
        key = r["name"].lower()
        r["exists"] = (_("ya existe (mismo nombre)") if key in names else
                       _("ya existe (misma dirección)") if r["host"].lower() in addrs else
                       _("nombre repetido en Zabbix") if key in seen else "")
        seen.add(key)
        r["ok"] = bool(r["name"] and r["host"] and not r["exists"])
    for k in [k for k, v in _ZBX.items() if time.time() - v["at"] > 1800]:
        _ZBX.pop(k, None)
    key = secrets.token_urlsafe(16)
    _ZBX[key] = {"user": user.id, "at": time.time(), "rows": rows}
    log_action(request, user, "zabbix_connect", f"{cli.url} (Zabbix {cli.version}): {len(rows)} hosts")
    # grupos de Zabbix con cuántos hosts tiene cada uno y cuántos se pueden importar
    zgroups = {}
    for r in rows:
        r["groups"] = r["groups"] or [_("Sin grupo")]
        for g in r["groups"]:
            n = zgroups.setdefault(g, [0, 0])
            n[0] += 1
            n[1] += r["ok"]
    zgroups = sorted(zgroups.items(), key=lambda kv: kv[0].lower())
    return _zbx_form(request, user, url=url, verify=verify, mode=mode, username=username, key=key, rows=rows,
                     zversion=cli.version, zgroups=zgroups)


@app.post("/devices/import/zabbix/create")
async def device_zabbix_create(request: Request):
    """Crea los hosts marcados. Sin credencial quedan desactivados (no se respaldan) hasta que se les asigne una."""
    user = require(request, "admin")
    form = await request.form(max_fields=100000)
    job = _ZBX.get(form.get("key") or "")
    if not job or job["user"] != user.id:
        flash(request, _("La lista de Zabbix caducó: vuelve a conectar."), "error")
        return go("/devices/import/zabbix")
    cred_id = int(form.get("credential_id") or 0) or None
    group_id = int(form.get("group_id") or 0) or None
    created, skipped = 0, 0
    with SessionLocal() as db:
        if cred_id and not db.get(Credential, cred_id):
            cred_id = None
        if group_id and not db.get(DeviceGroup, group_id):
            group_id = None
        names = {n.lower() for n in db.scalars(select(Device.name))}
        zg = set(form.getlist("zg"))  # solo se importan los hosts de los grupos de Zabbix elegidos
        for i in form.getlist("sel"):
            if not str(i).isdigit() or int(i) >= len(job["rows"]):
                continue
            r = job["rows"][int(i)]
            if not zg.intersection(r["groups"]):
                continue
            dtype = form.get(f"t_{i}") or r["type"] or "generic"
            if not r["name"] or not r["host"] or r["name"].lower() in names:
                skipped += 1
                continue
            db.add(Device(name=r["name"], host=r["host"], device_type=dtype if dtype in PROFILE_MAP else "generic",
                          credential_id=cred_id, group_id=group_id, protocol="ssh", port=22,
                          enabled=bool(cred_id), notes=r["description"] or None, location=r["location"],
                          model=r["model"], serial=r["serial"]))
            names.add(r["name"].lower())
            created += 1
        db.commit()
    _ZBX.pop(form.get("key"), None)
    log_action(request, user, "device_import_zabbix", f"{created} creados, {skipped} omitidos")
    flash(request, _f("{0} equipos importados desde Zabbix", created))
    if created and not cred_id:
        flash(request, _("Quedaron desactivados: edita cada uno para asignarle la credencial SSH (y el grupo) y actívalo."))
    if skipped:
        flash(request, _f("{0} omitidos porque ya existían o no tenían dirección", skipped), "error")
    return go("/devices")


@app.get("/devices/{dev_id}")
def device_detail(request: Request, dev_id: int, a: int = 0, b: int = 0, mode: str = "sbs", ctx: int = 3):
    user = require(request)
    check_device(user, dev_id)
    from .firmware import list_images, supports_upgrade
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        if not dev:
            return go("/devices")
        images = [i for i in list_images() if not i.device_type_filter
                  or re.search(i.device_type_filter, dev.device_type)] if supports_upgrade(dev.device_type) else []
        (dev.group, dev.credential)  # carga la relación antes de cerrar la sesión
        versions = db.scalars(select(ConfigVersion).where(ConfigVersion.device_id == dev_id)
                              .order_by(ConfigVersion.id.desc()).limit(200)).all()
        comp = db.scalars(select(ComplianceResult).where(ComplianceResult.device_id == dev_id)).all()
        for c in comp:
            (c.rule.name, c.policy.name)  # carga la relación antes de cerrar la sesión
        vulns = db.scalars(select(Vulnerability).where(Vulnerability.device_id == dev_id)
                           .order_by(Vulnerability.score.desc().nulls_last())).all()
        events = db.scalars(select(Event).where(Event.device_id == dev_id).order_by(Event.id.desc()).limit(30)).all()
        inventory = try_decrypt(dev.inventory_raw_enc, "") if dev.inventory_raw_enc else ""
        # línea de tiempo «Señal»: número de versión por equipo (v1…vN), origen, tamaño anormal y comparación A/B
        total_v = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == dev_id)) or 0
        trig = {"manual": _("Manual"), "scheduled": _("Programado"), "syslog": "Syslog", "push": "Push", "api": "API", "console": _("Consola")}
        tl = []
        from . import units
        for i, v in enumerate(versions):
            prev = next((x for x in versions[i + 1:] if x.kind == v.kind), None)
            same_unit = prev is not None and not units.differ(prev.serial, v.serial)
            tl.append({"id": v.id, "n": total_v - i, "kind": v.kind, "src": trig.get(v.trigger, v.trigger),
                       "who": v.username or "", "when": v.created_at, "label": v.label,
                       "base": v.id == dev.baseline_version_id, "inc": bool(same_unit and prev.size and v.size < prev.size * 0.5),
                       "serial": v.serial, "other": v.serial if units.other_unit(dev, v) else "",
                       "locked": bool(v.protected), "swap": bool(prev and not same_unit), "prev_serial": prev.serial if prev else "",
                       "added": v.added, "removed": v.removed, "first": i == total_v - 1, "size": v.size, "fw": v.fw_version})
        vnum = {t["id"]: t["n"] for t in tl}
        fw_of = {t["id"]: t["fw"] for t in tl}
        last_fw = next((t["fw"] for t in tl if t["kind"] == "running"), None)
        if dev.baseline_version_id and dev.baseline_version_id not in fw_of:
            bv = db.get(ConfigVersion, dev.baseline_version_id)
            fw_of[dev.baseline_version_id] = bv.fw_version if bv else None
        ids = [v.id for v in versions]
        va_id = a if a in ids else (ids[1] if len(ids) > 1 else (ids[0] if ids else 0))
        vb_id = b if b in ids else (ids[0] if ids else 0)
        if va_id and vb_id and va_id > vb_id:
            va_id, vb_id = vb_id, va_id  # A siempre la más antigua
        cmp = None
        key_error = False
        if va_id and vb_id:
            va, vb = db.get(ConfigVersion, va_id), db.get(ConfigVersion, vb_id)
            ta, tb = try_decrypt(va.content_enc), try_decrypt(vb.content_enc)
            if ta is None or tb is None:
                key_error = True
                ta, tb = ta or "", tb or ""
            add_n, del_n = services.diff_stats(ta, tb)
            rows, cut = services.cap_rows(services.side_by_side(ta, tb, ctx if ctx < 9999 else 100000))
            cmp = {"a": va, "b": vb, "rows": rows, "cut": cut, "summary": services.diff_summary(ta, tb), "n": add_n + del_n}
            from . import fwtag  # noqa: E402
            cmp.update({"fwa": va.fw_version, "fwb": vb.fw_version, "fwrows": fwtag.mark_rows(rows, va.fw_version, vb.fw_version),
                        "fw_diff": bool(va.fw_version and vb.fw_version and not fwtag.same(va.fw_version, vb.fw_version)),
                        "fw_same": fwtag.same(va.fw_version, vb.fw_version)})
            if units.differ(va.serial, vb.serial):  # dos aparatos: sus diferencias no son de una actualización
                cmp.update({"units": (va.serial, vb.serial), "fw_diff": False, "fw_same": False,
                            "fwrows": fwtag.mark_rows(rows, None, None)})
        drift_n = 0
        if dev.baseline_drift and dev.baseline_version_id and versions:
            base_v = db.get(ConfigVersion, dev.baseline_version_id)
            last_run = next((v for v in versions if v.kind == "running"), None)
            if base_v and last_run:
                drift_n = sum(services.diff_stats(try_decrypt(base_v.content_enc, ""), try_decrypt(last_run.content_enc, "")))
        from . import ports as ports_mod
        last_run = next((v for v in versions if v.kind == "running"), None)
        pinfo = ports_mod.view(dev, try_decrypt(last_run.content_enc, "") if last_run else "")
        unit = units.notice(db, dev, device_scope(user)) if dev.retired_at is None else None
        audit_rows = db.scalars(select(AuditLog).where(or_(AuditLog.detail.like(f"%{dev.name}%"),
                                                           AuditLog.detail.like(f"%device={dev_id}%")))
                                .order_by(AuditLog.id.desc()).limit(20)).all()
    from . import eol
    with SessionLocal() as db:
        entry = eol.match_entry(dev, list(db.scalars(select(eol.EolEntry))))
    # cumplimiento agrupado por política: las infracciones primero (críticas antes) y «Corregir N» por política
    sev_rank = {"critical": 0, "major": 1, "minor": 2}
    groups: dict[int, dict] = {}
    for c in comp:
        g = groups.setdefault(c.policy_id, {"policy": c.policy, "results": [], "fails": 0, "fixable": 0, "crit": 0})
        g["results"].append(c)
        if not c.passed:
            g["fails"] += 1
            g["fixable"] += bool(c.rule.remediation)
            g["crit"] += c.rule.severity == "critical"
    for g in groups.values():
        g["results"].sort(key=lambda c: (c.passed, sev_rank.get(c.rule.severity, 3), c.rule.name))
    comp_groups = sorted(groups.values(), key=lambda g: (-g["crit"], -g["fails"], g["policy"].name))
    from . import fwupdates as _fwu
    from .routes_ops import FW_SOURCES as _FW_SOURCES
    from .console import console_allowed
    prof_l = get_profile(dev.device_type)
    # la licencia guardada no está completa (WatchGuard: sin la firma de la Web UI no se puede restaurar)
    license_partial = bool(dev.license_enc and prof_l.license_mark and not re.search(
        prof_l.license_mark, try_decrypt(dev.license_enc, "") or ""))
    from . import licenses as _lic  # servicios de la licencia y su vencimiento
    license_groups = _lic.groups(try_decrypt(dev.license_enc, "") or "") if dev.license_enc else []
    from . import retire as _ret
    from . import zbxcorr
    from . import devhealth
    return render(request, "device.html", user, key_error=key_error, can_console=console_allowed(user, dev.id), device=dev,
                  health=devhealth.view(dev), health_disk_pct=services._int_setting("health_disk_pct", 90),
                  health_temp_c=services._int_setting("health_temp_c", 80),
                  zbx_on=zbxcorr.enabled(),
                  ret=_ret.links(dev), unit=unit,
                  fw_of=fw_of, last_fw=last_fw,
                  ports=pinfo, license_partial=license_partial, license_groups=license_groups, license_soon=_lic.SOON,
                  versions=versions, comp=comp, vulns=vulns, kev=services.kev_ids(), comp_groups=comp_groups,
                  fw_wait_min=__import__("app.fwverify", fromlist=["x"]).wait_minutes(),
                  comp_fails=sum(g["fails"] for g in comp_groups),
                  vuln_high=sum(1 for v in vulns if (v.severity or "").upper() in ("CRITICAL", "HIGH")),
                  events=events, inventory=inventory, profile=get_profile(dev.device_type), images=images,
                  eol_entry=entry, eol_status=eol.status(entry), eol_labels=eol.STATUS_LABEL,
                  eol_sev=eol.STATUS_SEV, tl=tl, vnum=vnum, total_v=total_v, cmp=cmp, mode=mode, ctx=ctx,
                  crit_cves=sum(1 for v in vulns if (v.severity or "").upper() == "CRITICAL"),
                  open_events=sum(1 for e in events if not e.acknowledged), audit_rows=audit_rows, drift_n=drift_n,
                  audited_at=max((c.checked_at for c in comp if c.checked_at), default=None),
                  cve_at=services.cve_scanned_at(dev.id) or max((v.found_at for v in vulns if v.found_at),
                                                                    default=None),
                  cve_state=services.cve_scan_state(dev.id),
                  fwu=_fwu.for_device(dev.id), fw_state=_fwu.state(dev.id), fw_dl=_fwu.download_state(dev.id), fw_sources=_FW_SOURCES,
                  fw_have=_fwu.in_library(dev.device_type, (_fwu.for_device(dev.id) or {}).get("target")),
                  latest_run=next((t["id"] for t in tl if t["kind"] == "running"), None),
                  fxi=fxi.context(dev, tl) if dev.device_type == "watchguard_fireware" else None,
                  mtf=mtfiles.context(dev, tl) if dev.device_type == "mikrotik_routeros" else None)


@app.post("/devices/{dev_id}/backup")
def device_backup(request: Request, dev_id: int):
    user = require(request, "operator")
    check_device(user, dev_id)
    res = services.backup_device(dev_id, "manual", user.username)
    log_action(request, user, "backup", f"device={dev_id} -> {res}")
    msgs = {"changed": _("Respaldo realizado: se detectaron cambios"), "unchanged": _("Respaldo realizado: sin cambios"),
            "first": _("Primer respaldo guardado"), "error": _("El respaldo falló (ver detalle)"),
            "busy": _("El equipo está ocupado con otra tarea"),
            "disabled": _("El equipo está desactivado: OpenNCCM no se conecta con él. Actívalo para respaldarlo."),
            "queued": _("Pedido al recolector de su sede: la copia llega en cuanto la haga.")}
    flash(request, msgs.get(res, res), "error" if res in ("error", "busy", "disabled") else "ok")
    return go(f"/devices/{dev_id}")


@app.get("/devices/{dev_id}/license")
def device_license(request: Request, dev_id: int):
    """Licencia guardada en el primer respaldo (feature key de WatchGuard), como archivo de texto."""
    user = require(request)
    check_device(user, dev_id)
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        if dev is None or not dev.license_enc:
            return go(f"/devices/{dev_id}")
        text, name, at = decrypt(dev.license_enc), dev.name, dev.license_at
    log_action(request, user, "license_download", name)
    return PlainTextResponse(text + "\n", headers={
        "Content-Disposition": f'attachment; filename="{name}_licencia_{at:%Y%m%d}.txt"'})


@app.post("/devices/{dev_id}/mikrotik-backup")
async def device_mikrotik_backup(request: Request, dev_id: int):
    """Descarga el .backup de un MikroTik, hecho en el momento (no se guarda en OpenNCCM)."""
    user = require(request, "operator")
    check_device(user, dev_id)
    form = await request.form()
    try:
        fname, data = services.mikrotik_backup_file(dev_id, (form.get("password") or "").strip())
    except Exception as e:  # noqa: BLE001 - el motivo se muestra tal cual
        flash(request, _f("No se pudo traer el .backup: {0}", str(e).splitlines()[0][:300] if str(e) else e.__class__.__name__), "error")
        return go(f"/devices/{dev_id}")
    with SessionLocal() as db:
        name = db.get(Device, dev_id).name
    log_action(request, user, "mikrotik_backup", f"device={dev_id} {len(data)} bytes")
    fname = re.sub(r"[^\w.-]+", "_", name) + "_" + fname.removeprefix("opennccm-")
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.post("/devices/{dev_id}/compliance")
def device_compliance(request: Request, dev_id: int):
    user = require(request, "operator")
    check_device(user, dev_id)
    p, f = services.run_compliance(dev_id)
    flash(request, _f("Cumplimiento: {0} reglas OK, {1} infracciones", p, f), "ok" if f == 0 else "error")
    return go(f"/devices/{dev_id}#compliance")


@app.post("/devices/{dev_id}/cve")
def device_cve(request: Request, dev_id: int):
    user = require(request, "operator")
    check_device(user, dev_id)
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        has_version = bool(dev and dev.os_version)
    if not has_version:
        flash(request, _("Sin versión de firmware en inventario: haga un respaldo primero"), "error")
    elif services.start_cve_scan(dev_id):
        log_action(request, user, "cve_scan", f"device={dev_id}")
    return go(f"/devices/{dev_id}#vulns")


@app.get("/devices/{dev_id}/cve/status")
def device_cve_status(request: Request, dev_id: int):
    """Estado de la búsqueda de CVE en segundo plano (la pestaña Vulnerabilidades lo consulta mientras busca)."""
    user = require(request)
    check_device(user, dev_id)
    st = services.cve_scan_state(dev_id)
    return {"running": st["running"] is not None, "last_at": (st["last"] or {}).get("at")}


@app.post("/cve/all")
def cve_all(request: Request):
    user = require(request, "operator")
    ids = filter_ids(user, services.device_ids())
    services.jobs.submit(services.scan_cves_many, ids)
    log_action(request, user, "cve_scan_all")
    flash(request, _f("Escaneo de vulnerabilidades lanzado para {0} equipos (puede tardar)", len(ids)))
    return go("/vulns")


# --------------------------------------------------------------------------- versiones y diff
@app.get("/versions/{ver_id}")
def version_view(request: Request, ver_id: int, raw: int = 0):
    user = require(request)
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        if not v:
            return go("/")
        check_device(user, v.device_id)
        text = decrypt(v.content_enc)
        v.device.name  # carga la relación antes de cerrar la sesión
        is_baseline = v.device.baseline_version_id == v.id
        if raw:
            log_action(request, user, "config_download", f"{v.device.name} v{v.id}")
            if get_profile(v.device.device_type).backup == "cat /tmp/system.cfg":
                # airOS (airMAX M/AC), airFiber y AP UniFi: el mismo archivo del equipo, «system.cfg», listo para
                # subirlo en airOS › System › Configuration Management › Upload Configuration
                return Response(text, media_type="application/octet-stream",
                                headers={"Content-Disposition": 'attachment; filename="system.cfg"'})
            ext = {"mikrotik_routeros": "rsc", "watchguard_fireware": "xml"}.get(v.device.device_type, "txt")
            fname = f"{v.device.name}_{v.kind}_{v.created_at:%Y%m%d-%H%M}.{ext}"
            from . import fwtag
            prof_dl = get_profile(v.device.device_type)
            ftag = fwtag.file_tag(prof_dl.label, prof_dl.vendor, v.fw_version)
            if ftag and ext != "xml":  # con el firmware de la copia en el nombre: «SW-Miramar_v4_EdgeSwitch-1.11.1.txt»
                n_dl = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == v.device_id,
                                                                            ConfigVersion.id <= v.id))
                fname = f"{v.device.name}_v{n_dl}_{ftag}.{ext}"
            if ext == "xml":  # WatchGuard: el XML tal como lo da el Firebox (lo abre Policy Manager), «EQUIPO_v48.xml»
                n = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == v.device_id,
                                                                         ConfigVersion.id <= v.id))
                fname = f"{v.device.name}_v{n}.xml"
                return Response(text, media_type="application/xml",
                                headers={"Content-Disposition": f'attachment; filename="{fname}"'})
            return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{fname}"'})
        prev = db.scalars(select(ConfigVersion).where(ConfigVersion.device_id == v.device_id,
                                                      ConfigVersion.kind == v.kind, ConfigVersion.id < v.id)
                          .order_by(ConfigVersion.id.desc()).limit(1)).first()
        current = services.latest_version(db, v.device_id, v.kind)
        from . import units
        other = units.other_unit(v.device, v)
        small = not other and _suspiciously_small(v, current)
        n = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == v.device_id,
                                                                  ConfigVersion.id <= v.id)) or 1
    from . import fwtag
    return render(request, "version.html", user, v=v, text=text, prev=prev, is_baseline=is_baseline, other=other,
                  small=small, current=current, n=n, lines=text.splitlines(), fw_line=fwtag.source_line(text, v.fw_version),
                  fw_old=bool(v.fw_version and v.device.os_version and not fwtag.same(v.fw_version, v.device.os_version)))


def _suspiciously_small(v, current) -> bool:
    """Una versión mucho más pequeña que la actual suele ser un respaldo cortado: revertir a ella borraría lo que falta."""
    return bool(current and current.id != v.id and current.size and v.size < current.size * 0.5)


@app.post("/versions/{ver_id}/label")
async def version_label(request: Request, ver_id: int):
    user = require(request, "operator")
    form = await request.form()
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        check_device(user, v.device_id)
        label = (form.get("label") or "").strip() or None
        if v.protected and label is None:
            if user.role != "admin":
                flash(request, _("Esta copia está protegida: solo un administrador puede quitarle la etiqueta."), "error")
                return go(f"/versions/{ver_id}")
            v.protected = False  # sin etiqueta vuelve a contar para la retención
        v.label = label
        db.commit()
    log_action(request, user, "version_label", f"v{ver_id}={form.get('label')}")
    return go(f"/versions/{ver_id}")


@app.post("/versions/{ver_id}/baseline")
def version_baseline(request: Request, ver_id: int):
    """Marca la versión como línea base del equipo (configuración de referencia)."""
    user = require(request, "operator")
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        check_device(user, v.device_id)
        if v.kind != "running":
            flash(request, _("Solo una configuración en ejecución puede ser línea base"), "error")
            return go(f"/versions/{ver_id}")
        dev = v.device
        from . import units
        if units.other_unit(dev, v):
            flash(request, _("Una copia de otro aparato no puede ser la línea base de este equipo."), "error")
            return go(f"/versions/{ver_id}")
        dev.baseline_version_id = v.id
        v.label = v.label or "baseline"
        latest = services.latest_version(db, dev.id)
        dev.baseline_drift = latest is not None and services.versions_differ(v, latest, get_profile(dev.device_type))
        db.commit()
        name = dev.name
    log_action(request, user, "baseline_set", f"{name} -> v{ver_id}")
    flash(request, _f("Versión #{0} marcada como línea base de {1}", ver_id, name))
    return go(f"/versions/{ver_id}")


@app.post("/devices/{dev_id}/baseline/clear")
def baseline_clear(request: Request, dev_id: int):
    """Quita la línea base del equipo (la desactiva, como se activó: a mano). No borra nada: la versión que era la base
    sigue en el historial con su etiqueta; el equipo deja de avisar «Difiere de la base» hasta que se marque otra."""
    user = require(request, "operator")
    check_device(user, dev_id)
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        if dev is None:
            return go("/devices")
        old, name = dev.baseline_version_id, dev.name
        if not old:
            flash(request, _("El equipo no tiene línea base definida"), "error")
            return go(f"/devices/{dev_id}")
        n = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == dev_id,
                                                                  ConfigVersion.id <= old))
        dev.baseline_version_id, dev.baseline_drift = None, False
        db.commit()
    log_action(request, user, "baseline_cleared", f"{name}: era v{n} (#{old})")
    flash(request, _f("Se quitó la línea base de {0}. La versión {1} sigue en el historial.", name, n))
    return go(f"/devices/{dev_id}")


@app.get("/devices/{dev_id}/baseline-diff")
def baseline_diff(request: Request, dev_id: int):
    user = require(request)
    check_device(user, dev_id)
    with SessionLocal() as db:
        dev = db.get(Device, dev_id)
        latest = services.latest_version(db, dev_id)
        if not dev.baseline_version_id or not latest:
            flash(request, _("El equipo no tiene línea base definida"), "error")
            return go(f"/devices/{dev_id}")
    return go(f"/devices/{dev_id}?a={dev.baseline_version_id}&b={latest.id}#versions")


@app.get("/diff")
def diff_view(request: Request, a: int = 0, b: int = 0, ctx: int = 3, view: str = "side", raw: int = 0):
    user = require(request)
    scope = device_scope(user)
    with SessionLocal() as db:
        if not a or not b:  # «Comparar configuraciones» sin elegir: las dos últimas versiones del primer equipo visible
            q0 = select(ConfigVersion).where(ConfigVersion.kind == "running").order_by(ConfigVersion.id.desc()).limit(1)
            if scope is not None:
                q0 = q0.where(ConfigVersion.device_id.in_(scope))
            last = db.scalars(q0).first()
            if last:
                two = db.scalars(select(ConfigVersion.id).where(ConfigVersion.device_id == last.device_id)
                                 .order_by(ConfigVersion.id.desc()).limit(2)).all()
                a, b = (two[-1], two[0]) if not a and not b else (a or two[-1], b or two[0])
        va, vb = db.get(ConfigVersion, a), db.get(ConfigVersion, b)
        if not va or not vb:
            flash(request, _("Seleccione dos versiones"), "error")
            return go("/")
        check_device(user, va.device_id)
        check_device(user, vb.device_id)
        (va.device.name, vb.device.name)  # carga la relación antes de cerrar la sesión
        ta, tb = decrypt(va.content_enc), decrypt(vb.content_enc)
        lines = services.diff_lines(ta, tb, f"{va.device.name} #{va.id}", f"{vb.device.name} #{vb.id}", ctx)
        if raw:  # «.diff»: descarga en formato diff unificado
            fname = f"{va.device.name}_v{va.id}_{vb.device.name}_v{vb.id}.diff"
            body = "\n".join(lines) + "\n"
            return PlainTextResponse(body, headers={"Content-Disposition": f'attachment; filename="{fname}"'})
        rows = services.side_by_side(ta, tb, ctx if ctx < 9999 else 100000)
        # selectores del prototipo: equipo (izquierda / derecha) y sus versiones, numeradas v1…vN por equipo
        devs = [d for d in db.scalars(select(Device).order_by(Device.name)) if scope is None or d.id in scope]
        vers: dict[int, list] = {}
        for d in devs:
            vs = db.execute(select(ConfigVersion.id, ConfigVersion.kind, ConfigVersion.created_at)
                            .where(ConfigVersion.device_id == d.id).order_by(ConfigVersion.id)).all()
            vers[d.id] = [{"id": i, "n": k + 1, "kind": kind, "when": when} for k, (i, kind, when) in enumerate(vs)][::-1][:60]
        vn = {x["id"]: x["n"] for lst in vers.values() for x in lst}
        vn.setdefault(va.id, va.id)
        vn.setdefault(vb.id, vb.id)
    added, removed = services.diff_stats(ta, tb)
    rows, cut = services.cap_rows(rows)
    cmp = {"a": va, "b": vb, "rows": rows, "cut": cut, "summary": services.diff_summary(ta, tb), "n": added + removed}
    from . import fwtag  # noqa: E402
    cmp.update({"fwa": va.fw_version, "fwb": vb.fw_version, "fwrows": fwtag.mark_rows(rows, va.fw_version, vb.fw_version),
                "fw_diff": bool(va.fw_version and vb.fw_version and not fwtag.same(va.fw_version, vb.fw_version)),
                "fw_same": fwtag.same(va.fw_version, vb.fw_version)})
    from . import units
    if va.device_id == vb.device_id and units.differ(va.serial, vb.serial):
        cmp.update({"units": (va.serial, vb.serial), "fw_diff": False, "fw_same": False,
                    "fwrows": fwtag.mark_rows(rows, None, None)})
    return render(request, "diff.html", user, va=va, vb=vb, cmp=cmp, ctx=ctx, view=view, devs=devs, vers=vers, vn=vn,
                  mode="u" if view == "unified" else "sbs", vers_js={str(k): [x["id"] for x in v] for k, v in vers.items()})


@app.post("/versions/{ver_id}/rollback")
async def version_rollback(request: Request, ver_id: int):
    user = require(request, "operator")
    form = await request.form()
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        check_device(user, v.device_id)
        dev_id, name = v.device_id, v.device.name
        from . import units
        blocked = units.rollback_block(v.device, v)
        small = _suspiciously_small(v, services.latest_version(db, dev_id, v.kind))
    if blocked:
        flash(request, blocked, "error")
        log_action(request, user, "rollback_blocked", f"{name} -> v{ver_id}: otro aparato")
        return go(f"/versions/{ver_id}")
    if small and form.get("confirm") != "1":
        flash(request, _f("No se creó la reversión: la versión #{0} es mucho más pequeña que la actual y probablemente es un respaldo incompleto. Revise el aviso de esta página.", ver_id), "error")
        return go(f"/versions/{ver_id}")
    cmds, notes = services.rollback_commands(dev_id, ver_id)
    if cmds is None:
        flash(request, notes[0], "error")
        return go(f"/versions/{ver_id}")
    if not cmds:
        flash(request, _("La versión seleccionada es igual a la actual: nada que revertir"))
        for n in notes:
            flash(request, n, "error")
        return go(f"/versions/{ver_id}")
    cr_id = _create_cr(user, f"Reversión de {name} a la versión #{ver_id}", "\n".join(cmds), {}, [dev_id],
                       is_rollback=True, notes=notes, rollback_version_id=ver_id)
    log_action(request, user, "rollback_request", f"{name} -> v{ver_id}")
    flash(request, _("Se generó la solicitud de reversión. Revise los comandos antes de aprobar."))
    return go(f"/changes/{cr_id}")


# --------------------------------------------------------------------------- restaurar una copia en otro equipo
def _restore_ctx(db, v, user):
    """Datos comunes de la página «Restaurar en otro equipo»."""
    from . import restore
    src = v.device
    others = [d for d in db.scalars(select(Device).where(Device.device_type == src.device_type, Device.id != src.id)
                                    .order_by(Device.name))]
    n = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == v.device_id,
                                                              ConfigVersion.id <= v.id)) or 1
    prof = get_profile(src.device_type)
    from .rollback import rollback_supported
    return {"v": v, "src": src, "n": n, "profile": prof, "others": others,
            "same": {d.id for d in others if restore.same_model(src.model, d.model)},
            "can_cmd": rollback_supported(prof) and prof.key not in services.HTTP_ONLY,
            "serial_ok": restore.serial_supported(src.device_type),
            "serial_pre": restore.serial_pre(src.device_type),
            "inv_cmds": [c for c in (prof.inventory or "").split("\n") if c.strip()], "backup_cmd": prof.backup,
            "err_re": services.DEVICE_ERROR.pattern.removeprefix("(?im)"), "prompt_re": services.PROMPT_END}


@app.get("/versions/{ver_id}/restore")
def version_restore_page(request: Request, ver_id: int, job: str = ""):
    user = require(request, "admin")
    from . import restore
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        if not v or v.kind != "running":
            return go("/devices")
        check_device(user, v.device_id)
        ctx = _restore_ctx(db, v, user)
        ctx["src"].name  # carga la relación antes de cerrar la sesión
    j = restore.get(job, user.username) if job else None
    return render(request, "restore.html", user, job=job if j else "", jstate=j["state"] if j else "", **ctx)


@app.post("/versions/{ver_id}/restore/check")
async def version_restore_check(request: Request, ver_id: int):
    user = require(request, "admin")
    from . import restore
    form = await request.form()
    mode = form.get("mode", "")
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        if not v or v.kind != "running":
            return go("/devices")
        check_device(user, v.device_id)
        ctx = _restore_ctx(db, v, user)
        src = ctx["src"]
        target, target_id, label = None, None, ""
        if mode == "device":
            try:
                target_id = int(form.get("target_id") or 0)
            except ValueError:
                target_id = 0
            t = db.get(Device, target_id) if target_id else None
            if t is None or t.id == src.id or t.device_type != src.device_type:
                flash(request, _("Elija el equipo de destino."), "error")
                return go(f"/versions/{ver_id}/restore")
            check_device(user, t.id)
            if t.credential is None:
                flash(request, _f("{0} no tiene credencial asignada.", t.name), "error")
                return go(f"/versions/{ver_id}/restore")
            (t.credential.username, t.host)  # carga la credencial antes de cerrar la sesión
            target, label = t, f"{t.name} ({t.host})"
    if mode == "ssh":
        host = (form.get("host") or "").strip()
        user_n = (form.get("username") or "").strip()
        try:
            port = int(form.get("port") or 22)
        except ValueError:
            port = 0
        if not re.fullmatch(r"[A-Za-z0-9.:_-]{1,255}", host) or not user_n or not (0 < port < 65536):
            flash(request, _("Escriba la IP (o nombre), el puerto, el usuario y la contraseña del equipo nuevo."), "error")
            return go(f"/versions/{ver_id}/restore")
        target = restore.transient(src, host, port, user_n, form.get("password") or "", form.get("secret") or "")
        label = f"{host}:{port}"
    if target is None:
        return go(f"/versions/{ver_id}/restore")
    res = await run_in_threadpool(restore.check_ssh, ver_id, target, user.username, target_id)
    log_action(request, user, "restore_check", f"{src.name} v{ver_id} -> {label}: "
               + ("ok" if res["ok"] else res["error"][:200]))
    return render(request, "restore.html", user, res=res, target_label=label, mode=mode, job="", jstate="", **ctx)


@app.post("/versions/{ver_id}/restore/apply")
async def version_restore_apply(request: Request, ver_id: int):
    user = require(request, "admin")
    from . import restore
    form = await request.form()
    tok = form.get("token") or ""
    j = restore.get(tok, user.username)
    dest = j["target"].host if j and j.get("target") is not None else ""
    if not j or j["ver_id"] != ver_id or not restore.start(tok, user.username):
        flash(request, _("La validación caducó o ya se usó. Vuelva a validar el equipo de destino."), "error")
        return go(f"/versions/{ver_id}/restore")
    log_action(request, user, "restore_apply", f"v{ver_id} -> {dest}")
    return go(f"/versions/{ver_id}/restore?job={tok}")


@app.get("/restore/{tok}/status")
def version_restore_status(request: Request, tok: str):
    user = require(request, "admin")
    from . import restore
    j = restore.get(tok, user.username)
    if not j:
        return JSONResponse({"state": "missing"})
    return JSONResponse({"state": j["state"], "out": j["out"], "error": j["error"]})


@app.post("/versions/{ver_id}/restore/serial")
async def version_restore_serial(request: Request, ver_id: int):
    """Consola serie: el navegador manda lo que leyó del equipo; se valida el modelo y se devuelve el guion."""
    user = require(request, "admin")
    from . import restore
    with SessionLocal() as db:
        v = db.get(ConfigVersion, ver_id)
        if not v or v.kind != "running":
            return JSONResponse({"ok": False, "error": _("La versión no existe")}, 404)
        check_device(user, v.device_id)
        name = v.device.name
    try:
        body = await request.json()
    except ValueError:
        body = {}
    inv, cfg = str(body.get("inventory") or "")[:200000], str(body.get("config") or "")[:2000000]
    res = await run_in_threadpool(restore.serial_check, ver_id, inv, cfg)
    log_action(request, user, "restore_serial_check", f"{name} v{ver_id}: " + ("ok" if res["ok"] else res["error"][:200]))
    return JSONResponse(res)


# --------------------------------------------------------------------------- mapa de la red
def _topo_role_how(role: str, by: str, caps: list[str]) -> str:
    """Cómo se supo el tipo de equipo, para el panel del mapa."""
    if by == "caps":
        return _f("Capacidad anunciada: {0}.", ", ".join(caps))
    if by in ("model", "type"):
        return _("Tipo por su modelo o plataforma.")
    if by == "manual":
        return _("Tipo elegido a mano por un administrador.")
    if by == "radio":
        return _("Inalámbrico: tiene una interfaz wlan o wifi activa.")
    return _("No anuncia qué tipo de equipo es.")


def _topo_how(fby: str, n: dict, rby: str, rn: dict) -> str:
    """«Cómo se reconoció» un vecino descubierto: fabricante y tipo."""
    if fby == "platform":
        fam = _f("Por lo que anuncia: {0}.", n.get("platform"))
    elif fby == "mac":
        fam = _f("Por el fabricante de su dirección MAC ({0}).", n.get("mac"))
    elif fby == "port":
        fam = _f("Por el nombre de su puerto («{0}»).", n.get("remote_port"))
    else:
        fam = _("No anuncia nada que diga su fabricante.")
    return fam + " " + _topo_role_how("", rby, rn.get("caps") or [])


@app.get("/topology")
def topology_page(request: Request, group: int = 0, node: int = 0):
    """Equipos y enlaces descubiertos por LLDP/CDP. Los vecinos que no están en OpenNCCM se muestran aparte."""
    user = require(request)
    from . import topology
    scope = device_scope(user)
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        from .db import NetNode
        net_nodes = db.scalars(select(NetNode).order_by(NetNode.name)).all()
        # con un nodo: se leen también los demás equipos, para mostrar atenuados los vecinos de otros nodos
        devs = [d for d in db.scalars(select(Device).where(Device.retired_at.is_(None)).order_by(Device.name))
                if (scope is None or d.id in scope) and (not group or d.group_id == group)]
        node_names = {n.id: n.name for n in net_nodes}
        mine_ids = {f"d{d.id}" for d in devs if not node or d.node_id == node}
        other_node = {f"d{d.id}": node_names.get(d.node_id) for d in devs if node and d.node_id != node}
        hosts = [d.host.lower() for d in devs]
        by_ip = {d.host.lower(): d for d in devs if hosts.count(d.host.lower()) == 1}  # solo IP que no se repiten
        by_name = {topology.norm_name(d.name): d for d in devs}
        nodes = {f"d{d.id}": {"id": f"d{d.id}", "label": d.name, "kind": "dev", "status": d.last_status,
                              "href": f"/devices/{d.id}", "sub": d.host, "ip": d.host,
                              "fam": topology.VENDOR_FAMILY.get(get_profile(d.device_type).vendor, "other")}
                 for d in devs}
        edges: dict = {}
        with_data = clients = 0
        views = {}
        romon = {}
        for d in devs:
            with_data += bool(d.neighbors is not None)
            nb = json.loads(d.neighbors) if d.neighbors else []
            romon[d.id] = [n for n in nb if n.get("romon")]
            views[d.id], c = topology.network_view(topology.lldp_only(nb))
            clients += c
        # fabricante y tipo de cada vecino descubierto: lo que se reconozca desde cualquiera de los equipos que lo ven
        fams: dict = {}
        why: dict = {}
        for nbrs in views.values():
            for n in nbrs:
                key = topology.norm_name(n.get("remote_name")) or n.get("remote_ip")
                if fams.get(key, "other") == "other":
                    fams[key], fby = topology.family_why(n)
                    why.setdefault(key, {})["fam"] = (fby, n)
                role, rby = topology.role_why(n.get("platform") or "", n.get("caps"))
                if rby and not why.setdefault(key, {}).get("role"):
                    why[key]["role"] = (role, rby, n)
        types = get_setting("topology_types", "")
        allowed = {f for f, _l in topology.FAMILIES} if not types else set(types.split(","))
        hidden: dict = {}
        seen_caps: dict = {}
        for d in devs:
            for n in views[d.id]:
                # primero por nombre (el que anuncia el vecino), luego por IP
                t = by_name.get(topology.norm_name(n.get("remote_name"))) or by_ip.get((n.get("remote_ip") or "").lower())
                if t is not None and t.id == d.id:
                    continue
                if t is not None:
                    other = f"d{t.id}"
                    seen_caps.setdefault(t.id, []).extend(n.get("caps") or [])  # lo que el equipo anuncia a sus vecinos
                else:
                    key = topology.norm_name(n.get("remote_name")) or n.get("remote_ip")
                    if fams.get(key, "other") not in allowed:  # tipo de equipo que no se quiere en el mapa
                        hidden[key] = n.get("remote_name") or n.get("remote_ip") or key
                        continue
                    other = f"u:{key}"
                    if other not in nodes:
                        w = why.get(key, {})
                        role, rby, rn = w.get("role") or ("unknown", "", n)
                        nodes[other] = {"id": other, "label": n.get("remote_name") or n.get("remote_ip"),
                                        "kind": "new", "sub": n.get("remote_ip") or "", "platform": n.get("platform", ""), "mac": n.get("mac") or "",
                                        "ip": n.get("remote_ip") or "", "name": (n.get("remote_name") or "").split(".")[0],
                                        "fam": fams.get(key, "other"), "role": role,
                                        "how": _topo_how(*(w.get("fam") or ("", n)), rby, rn)}
                a, b = sorted([f"d{d.id}", other])
                pa, pb = (n.get("local_port", ""), n.get("remote_port", "")) if a == f"d{d.id}" else (n.get("remote_port", ""), n.get("local_port", ""))
                k = (a, b, topology.short_port(pa) if pa else "", topology.short_port(pb) if pb else "")
                kk = (a, b)
                same = [e for e in edges.get(kk, []) if (not e["pa"] or not pa or topology.short_port(e["pa"]) == topology.short_port(pa))
                        and (not e["pb"] or not pb or topology.short_port(e["pb"]) == topology.short_port(pb))]
                if same:  # el mismo enlace visto desde los dos extremos
                    same[0]["pa"] = same[0]["pa"] or pa
                    same[0]["pb"] = same[0]["pb"] or pb
                    same[0]["air"] = topology.is_wireless(same[0]["pa"], same[0]["pb"])
                else:
                    edges.setdefault(kk, []).append({"a": a, "b": b, "pa": pa, "pb": pb, "k": "|".join(k),
                                                     "air": topology.is_wireless(pa, pb)})
    # RoMON: los MikroTik que alcanza cada uno, unidos al salto anterior del camino (o a él, si están a un salto) con una
    # línea punteada, salvo que ya haya un enlace LLDP/CDP entre los dos
    # RoMON no informa IP: se toma la que anuncia el mismo equipo por MNDP/LLDP a otro (por MAC o por nombre) o, si no, la
    # de las tablas ARP guardadas en los respaldos (app/macfind.py). No agrega consultas a los equipos.
    nb_ip_mac, nb_ip_name = {}, {}
    for d in devs:
        for n in (json.loads(d.neighbors) if d.neighbors else []):
            ip = (n.get("remote_ip") or "").strip()
            if n.get("romon") or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
                continue
            src = (ip, (n.get("proto") or "lldp").upper(), d.name)
            if n.get("mac"):
                nb_ip_mac.setdefault(re.sub(r"[^0-9A-F]", "", n["mac"].upper()), src)
            if topology.norm_name(n.get("remote_name")):
                nb_ip_name.setdefault(topology.norm_name(n.get("remote_name")), src)
    romon_macs = {re.sub(r"[^0-9A-F]", "", (n.get("mac") or "").upper()) for lst in romon.values() for n in lst} - {""}
    arp_ip = {}
    if romon_macs:
        from .db import MacSeen
        names = {d.id: d.name for d in devs}
        with SessionLocal() as sdb:
            for r in sdb.scalars(select(MacSeen).where(MacSeen.kind == "arp", MacSeen.mac.in_(list(romon_macs)),
                                                       MacSeen.device_id.in_(list(names))).order_by(MacSeen.last_seen.desc())):
                arp_ip.setdefault(r.mac, (r.ip, names[r.device_id]))

    def romon_ip(x) -> tuple[str, str]:
        mac = re.sub(r"[^0-9A-F]", "", (x.get("mac") or "").upper())
        hit = nb_ip_mac.get(mac) or nb_ip_name.get(topology.norm_name(x.get("remote_name")))
        if hit:
            return hit[0], _f("La IP es la que anuncia por {0} a {1}.", "MNDP" if hit[1] == "MNDP" else hit[1], hit[2])
        if mac in arp_ip:
            return arp_ip[mac][0], _f("La IP sale de la tabla ARP de {0}.", arp_ip[mac][1])
        return "", _("RoMON no informa la IP y no aparece en las tablas ARP ni en los vecinos MNDP/LLDP leídos.")
    for d in devs:
        by_mac = {n["mac"]: n for n in romon.get(d.id, []) if n.get("mac")}
        for n in romon.get(d.id, []):
            def node_of(x):
                t = by_name.get(topology.norm_name(x.get("remote_name")))
                if t is not None:
                    return f"d{t.id}"
                key = topology.norm_name(x.get("remote_name")) or x.get("mac")
                nid = f"u:{key}"
                if nid not in nodes:
                    ip, ip_how = romon_ip(x)
                    nodes[nid] = {"id": nid, "label": x.get("remote_name") or x.get("mac"), "kind": "new", "sub": ip or x.get("mac") or "", "mac": x.get("mac") or "",
                                  "platform": x.get("platform", ""), "ip": ip, "name": (x.get("remote_name") or "").split(".")[0],
                                  "fam": "mikrotik", "role": topology.role_why(x.get("platform") or "")[0],
                                  "how": _("Encontrado por RoMON: no se sabe por qué puerto se conecta.") + " "
                                  + _f("ID RoMON: {0}.", x.get("mac") or "—") + " " + ip_how}
                return nid
            other = node_of(n)
            prev = by_mac.get(n.get("via")) if n.get("via") else None
            src = node_of(prev) if prev else f"d{d.id}"
            if src == other:
                continue
            a, b = sorted([src, other])
            if (a, b) in edges:  # ya hay un enlace con puertos (LLDP/CDP) o RoMON visto desde otro equipo
                continue
            edges[(a, b)] = [{"a": a, "b": b, "pa": "", "pb": "", "k": f"{a}|{b}|romon", "air": False, "romon": True}]
    for d in devs:  # tipo de los equipos de OpenNCCM: modelo, perfil o lo que anuncian a sus vecinos
        role, rby = topology.device_role(d.device_type, d.model, seen_caps.get(d.id), d.ports, d.map_role)
        nodes[f"d{d.id}"].update(role=role, how=_f("Es un equipo de OpenNCCM: {0}{1}.", get_profile(d.device_type).label,
                                                   (", " + d.model) if d.model else "")
                                 + " " + _topo_role_how(role, rby, sorted(set(seen_caps.get(d.id) or []))))
    links = [e for lst in edges.values() for e in lst]
    # cambios de vecinos de las últimas 24 h (app/nbwatch.py): nuevos resaltados y perdidos dibujados aparte
    from . import nbwatch
    nbm = nbwatch.marks([d.id for d in devs])

    def nb_node(x):
        t = by_name.get(topology.norm_name(x["name"]))
        return f"d{t.id}" if t is not None else f"u:{x['key']}"
    def same_port(e, dev_node, port):
        """El enlace sale de ese equipo por ese puerto (o no se sabe el puerto)."""
        mine = e["pa"] if e["a"] == dev_node else e["pb"]
        return not port or not mine or topology.short_port(mine) == topology.short_port(port)
    # Un equipo de OpenNCCM nunca se pinta entero como «nuevo» o «perdido» (sigue ahí, quizá con otro nombre o por otro
    # puerto): solo se marca el enlace de ese puerto. Visto en un laboratorio con tres VOSS: al renombrar un switch, el
    # vecino del nombre viejo «se pierde» y el del nombre nuevo «aparece».
    for x in nbm["new"]:
        nid, me = nb_node(x), f"d{x['dev']}"
        if nid in nodes and nid != me:
            if nodes[nid].get("kind") != "dev":
                nodes[nid]["chg"] = "new"
            for e in links:
                if {e["a"], e["b"]} == {nid, me} and same_port(e, me, x["port"]):
                    e["chg"] = "new"
    for x in nbm["lost"]:
        nid, me = nb_node(x), f"d{x['dev']}"
        if nid == me or me not in nodes:
            continue
        if nid not in nodes:
            nid = f"x:{x['key']}"
            nodes[nid] = {"id": nid, "label": x["name"], "kind": "lost", "sub": x.get("ip") or x.get("mac") or "",
                          "fam": "mikrotik" if x["romon"] else "other", "role": "unknown", "how": ""}
        if nodes[nid].get("kind") != "dev":
            nodes[nid]["chg"], nodes[nid]["lost_ago"] = "lost", x["ago"]
        live = [e for e in links if {e["a"], e["b"]} == {nid, me} and not e.get("chg")]
        hit = [e for e in live if x["port"] and same_port(e, me, x["port"]) and (e["pa"] if e["a"] == me else e["pb"])]
        if hit:  # el enlace de ese puerto todavía figura (no debería): se marca perdido
            for e in hit:
                e["chg"] = "lost"
        else:  # se dibuja aparte, aunque los dos sigan unidos por otro puerto
            a_, b_ = me, nid
            links.append({"a": a_, "b": b_, "pa": x["port"] if not x["romon"] else "", "pb": x.get("remote_port") or "",
                          "k": f"{a_}|{b_}|lost|{x['port']}", "air": False, "romon": x["romon"], "chg": "lost"})
    from . import vendorlogos
    dtype = {f"d{d.id}": d.device_type for d in devs}
    for n in nodes.values():
        if n["id"] in dtype:
            n["vl"] = vendorlogos.key(dtype[n["id"]])
            n["brand"] = vendorlogos.name(n["vl"])
        else:
            n["vl"] = vendorlogos.FAMILY.get(n.get("fam") or "other", "other")
            n["brand"] = vendorlogos.name(n["vl"]) if n["vl"] != "other" else ""
    if node:  # solo los enlaces que tocan un equipo del nodo; el otro extremo, si no es del nodo, va atenuado
        links = [e for e in links if e["a"] in mine_ids or e["b"] in mine_ids]
        near = {e["a"] for e in links} | {e["b"] for e in links}
        nodes = {k: v for k, v in nodes.items() if k in mine_ids or k in near}
        for k, v in nodes.items():
            if k in mine_ids:
                continue
            v["dim"] = True
            v["note"] = _f("en otro nodo: {0}", other_node[k]) if other_node.get(k) else (
                _("sin nodo") if k in other_node else _("no está en OpenNCCM"))
    linked = {e["a"] for e in links} | {e["b"] for e in links}
    show = [n for n in nodes.values() if n["id"] in linked]
    alone = [n for n in nodes.values() if n["id"] not in linked and n["kind"] == "dev" and not n.get("dim")]
    news = [n for n in show if n["kind"] == "new"]
    fam_count: dict = {}
    for n in show:
        if not n.get("dim"):  # con un nodo, los chips cuentan solo sus equipos
            fam_count[n["fam"]] = fam_count.get(n["fam"], 0) + 1
    return render(request, "topology.html", user, nodes=show, links=links, alone=alone, news=news, groups=groups,
                  families=topology.FAMILIES, fam_count=fam_count, roles={k: _(v) for k, v in topology.ROLES},
                  fam_names={k: _(v) for k, v in topology.FAMILIES},
                  labels={n["id"]: n["label"] for n in show},
                  group=group, with_data=with_data, clients=clients, hidden=sorted(hidden.values(), key=str.lower), total=len(mine_ids), enabled=get_setting("topology_enabled", "1") == "1",
                  nb_feed=nbm["feed"][:50], net_nodes=net_nodes, node=node, lay=__import__("app.topolayout", fromlist=["x"]).page_data(user))


# --------------------------------------------------------------------------- inventario de IP y VLAN
_IPAM_CACHE: dict = {}   # (versión, tipo) -> (IP, VLAN): una versión guardada no cambia, se lee una sola vez


def _ipam_parse(v, device_type: str):
    from . import ipam
    key = (v.id, device_type)
    if key not in _IPAM_CACHE:
        text = try_decrypt(v.content_enc) or ""
        if len(_IPAM_CACHE) > 20000:
            _IPAM_CACHE.clear()
        _IPAM_CACHE[key] = (ipam.ips(text, device_type), ipam.vlans(text, device_type)) if text else ([], [])
    return _IPAM_CACHE[key]


def _ipam_data(user, group: int = 0):
    """IP y VLAN de la última configuración de cada equipo, con IP repetidas y VLAN con nombres distintos."""
    import ipaddress

    scope = device_scope(user)
    rows, vrows = [], {}
    with SessionLocal() as db:
        devs = [d for d in db.execute(select(Device.id, Device.name, Device.device_type, Device.group_id)
                                      .where(Device.retired_at.is_(None)).order_by(Device.name))
                if not ((scope is not None and d.id not in scope) or (group and d.group_id != group))]
        last = services.latest_versions(db, None if scope is None and not group else [d.id for d in devs])
        for d in devs:
            v = last.get(d.id)
            if not v:
                continue
            ips, vls = _ipam_parse(v, d.device_type)
            for x in ips:
                net = ipaddress.IPv4Network(f"{x['ip']}/{x['prefix']}", strict=False)
                rows.append({"dev": d.name, "dev_id": d.id, "iface": x["interface"], "ip": x["ip"], "prefix": x["prefix"],
                             "net": str(net)})
            for vl in vls:
                e = vrows.setdefault(vl["id"], {"id": vl["id"], "names": set(), "devs": []})
                if vl["name"]:
                    e["names"].add(vl["name"])
                e["devs"].append((d.id, d.name))
    count: dict = {}
    for r in rows:
        count.setdefault(r["ip"], set()).add((r["dev_id"], r["iface"]))
    dups = sorted(ip for ip, where in count.items() if len(where) > 1)
    for r in rows:
        r["dup"] = r["ip"] in dups
    vl = sorted(vrows.values(), key=lambda e: e["id"])
    for e in vl:
        e["names"] = sorted(e["names"])
    return rows, dups, vl


@app.get("/ipam")
def ipam_page(request: Request, group: int = 0, tab: str = "ip"):
    user = require(request)
    rows, dups, vl = _ipam_data(user, group)
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
    return render(request, "ipam.html", user, rows=rows, dups=dups, vlans=vl, groups=groups, group=group,
                  tab="vlan" if tab == "vlan" else "ip", vmismatch=[e for e in vl if len(e["names"]) > 1])


@app.get("/ipam.csv")
def ipam_csv(request: Request, group: int = 0, tab: str = "ip"):
    user = require(request)
    rows, _dups, vl = _ipam_data(user, group)
    buf = io.StringIO()
    w = csv.writer(buf)
    if tab == "vlan":
        w.writerow(["vlan", "nombre", "equipos"])
        w.writerows([e["id"], " / ".join(e["names"]), ", ".join(n for _i, n in e["devs"])] for e in vl)
    else:
        w.writerow(["equipo", "interfaz", "ip", "prefijo", "red", "repetida"])
        w.writerows([r["dev"], r["iface"], r["ip"], r["prefix"], r["net"], "sí" if r["dup"] else ""] for r in rows)
    return csv_response("vlan" if tab == "vlan" else "ip", buf.getvalue().encode("utf-8-sig"))


# --------------------------------------------------------------------------- búsqueda
SEARCH_MAX = 100  # equipos con coincidencias que se muestran en «Buscar en configs» (los demás solo se cuentan)


@app.get("/search")
def search(request: Request, q: str = "", regex: int = 0, cs: int = 0, group: int = 0, latest: int = 0, sent: int = 0):
    """Buscar texto o expresiones regulares en las configuraciones (como el prototipo: grupo, mayúsculas y versiones)."""
    user = require(request)
    if not sent:  # sin enviar el formulario: por omisión, solo la última versión
        latest = 1
    results, err = [], ""
    more = {"devs": 0, "lines": 0}  # equipos con coincidencias que no se muestran (más de SEARCH_MAX)
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        if q:
            try:
                pat = re.compile(q if regex else re.escape(q), 0 if cs else re.IGNORECASE)
            except re.error as e:
                err = _f("La expresión regular no es válida: {0}", e)
                pat = None
            scope = device_scope(user)
            last = services.latest_versions(db) if pat and latest else {}
            for dev in db.scalars(select(Device).where(Device.retired_at.is_(None)).order_by(Device.name)) if pat else []:
                if (scope is not None and dev.id not in scope) or (group and dev.group_id != group):
                    continue
                vs = [last.get(dev.id)] if latest else db.scalars(
                    select(ConfigVersion).where(ConfigVersion.device_id == dev.id, ConfigVersion.kind == "running")
                    .order_by(ConfigVersion.id.desc()).limit(20)).all()
                for v in vs:
                    if not v:
                        continue
                    lines = decrypt(v.content_enc).splitlines()
                    hits = [i for i, line in enumerate(lines) if pat.search(line)]
                    if hits and len(results) >= SEARCH_MAX:  # se cuentan, pero no se dibujan (página de megas)
                        more["devs"] += 1
                        more["lines"] += len(hits)
                        break
                    if hits:
                        n = db.scalar(select(func.count(ConfigVersion.id)).where(ConfigVersion.device_id == dev.id,
                                                                                  ConfigVersion.id <= v.id))
                        results.append({"dev": dev, "v": v, "n": n, "lines": lines, "hits": hits[:50],
                                        "total": len(hits), "vend": dev.device_type})
                        break
    return render(request, "search.html", user, q=q, regex=regex, cs=cs, group=group, latest=latest, groups=groups,
                  results=results, err=err, total=sum(r["total"] for r in results) + more["lines"], more=more["devs"],
                  max_shown=SEARCH_MAX)


# --------------------------------------------------------------------------- credenciales y grupos
@app.get("/credentials")
def credentials(request: Request):
    user = require(request, "admin")
    with SessionLocal() as db:
        creds = db.scalars(select(Credential).order_by(Credential.name)).all()
        usage: dict[int, dict] = {}
        for d in db.scalars(select(Device).where(Device.retired_at.is_(None))):
            if d.credential_id:
                u = usage.setdefault(d.credential_id, {"n": 0, "ok": 0, "err": 0})
                u["n"] += 1
                if d.last_status == "ok":
                    u["ok"] += 1
                elif d.last_status == "error":
                    u["err"] += 1
    return render(request, "credentials.html", user, creds=creds, usage=usage)


@app.get("/credentials/new")
def credential_new(request: Request):
    user = require(request, "admin")
    return render(request, "cred_edit.html", user, c=None, used=0)


@app.get("/credentials/{cid}/edit")
def credential_edit(request: Request, cid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        c = db.get(Credential, cid)
        used = db.scalar(select(func.count(Device.id)).where(Device.retired_at.is_(None), Device.credential_id == cid)) or 0
    if c is None:
        return go("/credentials")
    return render(request, "cred_edit.html", user, c=c, used=used)


@app.get("/groups")
def groups_page(request: Request):
    user = require(request, "admin")
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        counts = dict(db.execute(select(Device.group_id, func.count(Device.id)).where(Device.retired_at.is_(None)).group_by(Device.group_id)).all())
    return render(request, "groups.html", user, groups=groups, counts=counts)


@app.post("/credentials")
async def credential_save(request: Request):
    user = require(request, "admin")
    form = await request.form()
    with SessionLocal() as db:
        cid = int(form.get("id") or 0)
        c = db.get(Credential, cid) if cid else Credential()
        c.name, c.username = form["name"].strip(), form["username"].strip()
        if form.get("password"):
            c.password_enc = encrypt(form["password"])
        if form.get("secret"):
            c.secret_enc = encrypt(form["secret"])
        if form.get("clear_secret") == "on":
            c.secret_enc = None
        if not cid:
            db.add(c)
        db.commit()
    log_action(request, user, "credential_save", form["name"])
    flash(request, _("Credencial guardada (cifrada con AES-256)"))
    return go("/credentials")


@app.post("/credentials/{cid}/delete")
def credential_delete(request: Request, cid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        c = db.get(Credential, cid)
        if c:
            db.delete(c)
            db.commit()
            log_action(request, user, "credential_delete", c.name)
    return go("/credentials")


@app.get("/groups/new")
def group_new(request: Request):
    user = require(request, "admin")
    return render(request, "group_edit.html", user, g=None, used=0)


@app.get("/groups/{gid}/edit")
def group_edit(request: Request, gid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        g = db.get(DeviceGroup, gid)
        used = db.scalar(select(func.count(Device.id)).where(Device.retired_at.is_(None), Device.group_id == gid)) or 0
    if g is None:
        return go("/groups")
    return render(request, "group_edit.html", user, g=g, used=used)


@app.post("/groups")
async def group_save(request: Request):
    """Crear un grupo o (con «id») cambiarle el nombre."""
    user = require(request, "admin")
    form = await request.form()
    name = (form.get("name") or "").strip()[:100]
    gid = int(form.get("id") or 0)
    if not name:
        return go("/groups")
    with SessionLocal() as db:
        if any(x.id != gid and x.name.lower() == name.lower() for x in db.scalars(select(DeviceGroup))):
            flash(request, _f("Ya hay un grupo «{0}».", name), "error")
            return go("/groups")
        g = db.get(DeviceGroup, gid) if gid else None
        if g is None:
            db.add(DeviceGroup(name=name))
        else:
            g.name = name
        db.commit()
    log_action(request, user, "group_edit" if gid else "group_create", name)
    flash(request, _f("Grupo «{0}» guardado.", name))
    return go("/groups")


@app.post("/groups/{gid}/delete")
def group_delete(request: Request, gid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        g = db.get(DeviceGroup, gid)
        if g:
            db.delete(g)
            db.commit()
            log_action(request, user, "group_delete", g.name)
    return go("/groups")


# --------------------------------------------------------------------------- configlets
@app.get("/configlets")
def configlets(request: Request):
    user = require(request)
    with SessionLocal() as db:
        items = db.scalars(select(Configlet).order_by(Configlet.name)).all()
        devs = [d for d in db.scalars(select(Device).where(Device.enabled.is_(True)))]
        allowed = set(filter_ids(user, [d.id for d in devs]))
        audit_rows = db.scalars(select(AuditLog.detail).where(AuditLog.action.in_(("configlet_exec", "change_request")))).all()
    from . import configlets_ui
    uses = {c.id: sum(1 for det in audit_rows if det and c.name in det) for c in items}
    data = configlets_ui.build(items, devs, allowed, uses)
    open_id = request.query_params.get("open")
    return render(request, "configlets.html", user, items=items, data=data,
                  open_id=int(open_id) if open_id and open_id.isdigit() else None)


@app.post("/configlets/{cid}/verify")
async def configlet_verify(request: Request, cid: int):
    """Sello «Verificada · versión» de un configlet: solo un administrador, y queda en Auditoría."""
    user = require(request, "admin")
    from . import verified
    data = await request.json()
    with SessionLocal() as db:
        c = db.get(Configlet, cid)
        if not c:
            return JSONResponse({"error": _("No existe el configlet.")}, 404)
        name = c.name
    v = verified.put("configlet", cid, str(data.get("verified_on") or ""))
    log_action(request, user, "configlet_verified" if v else "configlet_unverified", f"{name}{' · ' + v if v else ''}")
    return JSONResponse({"ok": True, "verified_on": v})


@app.get("/configlets/new")
@app.get("/configlets/{cid}/edit")
def configlet_form(request: Request, cid: int | None = None):
    user = require(request, "admin")
    with SessionLocal() as db:
        c = db.get(Configlet, cid) if cid else None
        src = request.query_params.get("from")
        if not cid and src and src.isdigit():  # «Duplicar»: un configlet nuevo con los datos de otro
            o = db.get(Configlet, int(src))
            if o:
                c = Configlet(name=_f("{0} (copia)", o.name), description=o.description, kind=o.kind, body=o.body,
                              device_type_filter=o.device_type_filter)
        types = [d.device_type for d in db.scalars(select(Device).where(Device.retired_at.is_(None)))]
    return render(request, "configlet_form.html", user, c=c, types=types)


@app.post("/configlets/new")
@app.post("/configlets/{cid}/edit")
async def configlet_save(request: Request, cid: int | None = None):
    user = require(request, "admin")
    form = await request.form()
    with SessionLocal() as db:
        c = db.get(Configlet, cid) if cid else Configlet()
        c.name, c.description = form["name"].strip(), form.get("description")
        c.kind, c.body = form.get("kind", "config"), form["body"]
        c.device_type_filter = form.get("device_type_filter") or None
        if not cid:
            db.add(c)
        db.commit()
    log_action(request, user, "configlet_save", form["name"])
    flash(request, _("Configlet guardado"))
    return go("/configlets")


@app.post("/configlets/{cid}/delete")
def configlet_delete(request: Request, cid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        c = db.get(Configlet, cid)
        if c:
            db.delete(c)
            db.commit()
            log_action(request, user, "configlet_delete", c.name)
    return go("/configlets")


def _parse_vars(text: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip().isidentifier():
                out[k.strip()] = v.strip()
    return out


@app.get("/configlets/{cid}/run")
def configlet_run_form(request: Request, cid: int):
    user = require(request, "operator")
    with SessionLocal() as db:
        c = db.get(Configlet, cid)
        stmt = select(Device).where(Device.enabled.is_(True)).order_by(Device.name)
        allowed = set(filter_ids(user, [d.id for d in db.scalars(stmt)]))
        devs = [d for d in db.scalars(stmt) if d.id in allowed and
                (not c.device_type_filter or re.search(c.device_type_filter, d.device_type))]
        for d in devs:
            d.group.name if d.group else None  # carga la relación antes de cerrar la sesión
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
    found_vars = sorted(set(re.findall(r"{{\s*([a-zA-Z_]\w*)", c.body)) - {"device"})
    from . import configlets_ui, vendorlogos, verified
    _fams, profs = configlets_ui.serves(c.device_type_filter)
    return render(request, "configlet_run.html", user, c=c, devices=devs, groups=groups, found_vars=found_vars,
                  require_approval=get_setting("require_approval", "1") == "1",
                  serves=configlets_ui.serves_text(c.device_type_filter, profs), vl={d.id: vendorlogos.key(d.device_type) for d in devs},
                  verified_on=verified.get("configlet", c.id), os_label="")


@app.post("/configlets/{cid}/run")
async def configlet_run(request: Request, cid: int):
    user = require(request, "operator")
    form = await request.form()
    requested = [int(x) for x in form.getlist("device_ids")]
    ids = filter_ids(user, requested)
    if len(ids) != len(requested):
        raise Forbidden()
    if not ids:
        flash(request, _("Seleccione al menos un dispositivo"), "error")
        return go(f"/configlets/{cid}/run")
    variables = _parse_vars(form.get("variables", ""))
    for k, v in form.items():  # campos por variable del panel «Ejecutar» (var_nombre)
        if k.startswith("var_") and k[4:].isidentifier() and str(v).strip():
            variables[k[4:]] = str(v).strip()
    with SessionLocal() as db:
        c = db.get(Configlet, cid)
        if c.kind == "exec":
            outputs = []
            devs = db.scalars(select(Device).where(Device.id.in_(ids))).all()
            futs = []
            for d in devs:
                try:
                    cmds = services.render_commands(c.body, d, variables)
                    futs.append((d.name, services.pool.submit(services.push_commands, d.id, cmds, True)))
                except Exception as e:  # noqa: BLE001
                    outputs.append((d.name, f"ERROR de plantilla: {e}"))
            for name, f in futs:
                try:
                    outputs.append((name, f.result(timeout=600)))
                except Exception as e:  # noqa: BLE001
                    outputs.append((name, f"ERROR: {e}"))
            log_action(request, user, "configlet_exec", f"{c.name} en {len(ids)} equipos")
            vend = {d.name: d.device_type
                    for d in devs}
            return render(request, "exec_result.html", user, c=c, outputs=outputs, vend=vend)
        title, body = c.name, c.body
    cr_id = _create_cr(user, form.get("title") or f"Configlet: {title}", body, variables, ids)
    log_action(request, user, "change_request", f"#{cr_id} {title}")
    return go(f"/changes/{cr_id}")


# --------------------------------------------------------------------------- solicitudes de cambio
def _create_cr(user, title, body, variables, ids, is_rollback=False, kind="config", firmware_id=None,
               reload=False, notes: list[str] | None = None, rollback_version_id: int | None = None) -> int:
    # la actualización de firmware siempre requiere aprobación
    auto = get_setting("require_approval", "1") != "1" and kind == "config"
    if services.example_addresses(body + " " + json.dumps(variables)):
        auto = False  # con direcciones de ejemplo nunca se ejecuta sola: alguien tiene que revisarla
    if notes:
        auto = False  # hay algo que revisar a mano: no se ejecuta sola
    if auto and kind == "config":
        with SessionLocal() as db:
            devs = list(db.scalars(select(Device).where(Device.id.in_(ids))))
            if services.lockout_risks(body, [(d, d.credential)[0] for d in devs]):
                auto = False  # podría dejar a OpenNCCM sin acceso: que lo revise un administrador
        if auto:
            from types import SimpleNamespace

            from . import impact
            try:  # si reinicia o apaga puertos y deja equipos aislados, alguien tiene que leer el impacto y aprobarla
                imp = impact.for_change(SimpleNamespace(device_ids=json.dumps(ids), variables=json.dumps(variables),
                                                        kind=kind, body=body, reload=reload), user)
            except Exception:  # noqa: BLE001
                imp = None
            if imp and imp["level"] in ("high", "medium", "nodata"):
                auto = False
    with SessionLocal() as db:
        cr = ChangeRequest(title=title, body=body, variables=json.dumps(variables), device_ids=json.dumps(ids),
                           requested_by=user.username, is_rollback=is_rollback, kind=kind,
                           firmware_id=firmware_id, reload=reload, notes="\n".join(notes) if notes else None,
                           rollback_version_id=rollback_version_id,
                           status="approved" if auto else "pending",
                           reviewed_by="(aprobación desactivada)" if auto else None)
        db.add(cr)
        db.commit()
        cr_id = cr.id
    if auto:
        services.jobs.submit(services.execute_change_request, cr_id)
    else:
        services.add_event("info", "Solicitud de cambio pendiente",
                           f"#{cr_id} '{title}' solicitada por {user.username} ({len(ids)} equipos)")
    return cr_id


@app.get("/changes")
def changes(request: Request, status: str | None = None):
    user = require(request)
    with SessionLocal() as db:
        if status is None:  # como el prototipo: se abre en «Por aprobar» si hay alguna pendiente
            status = "pending" if db.scalar(select(func.count(ChangeRequest.id))
                                            .where(ChangeRequest.status == "pending")) else ""
        stmt = select(ChangeRequest).order_by(ChangeRequest.id.desc()).limit(300)
        if status:
            stmt = stmt.where(ChangeRequest.status == status)
        scope = device_scope(user)
        items = [cr for cr in db.scalars(stmt)
                 if scope is None or set(json.loads(cr.device_ids)) <= scope]
        names = {d.id: d.name for d in db.scalars(select(Device))}
        counts = {st: db.scalar(select(func.count(ChangeRequest.id)).where(ChangeRequest.status == st)) or 0
                  for st in ("pending", "done", "rejected", "failed")}
    for cr in items:  # tipo y equipos, para la lista del prototipo
        cr.dev_names = [names.get(i, "?") for i in json.loads(cr.device_ids)]
        cr.kind_label = (_("Firmware") if cr.kind == "firmware" else _("Reversión") if cr.is_rollback
                         else _("Corrección de cumplimiento") if cr.title.startswith(("Corrección", "Corregir"))
                         else _("Configlet"))
        cr.kind_icon = ("chip" if cr.kind == "firmware" else "undo" if cr.is_rollback
                        else "wrench" if cr.title.startswith(("Corrección", "Corregir")) else "code")
    return render(request, "changes.html", user, items=items, status=status, counts=counts,
                  flow=get_setting("require_approval", "1") == "1")


@app.get("/changes/{cr_id}")
def change_detail(request: Request, cr_id: int):
    user = require(request)
    with SessionLocal() as db:
        cr = db.get(ChangeRequest, cr_id)
        ids = json.loads(cr.device_ids)
        if len(filter_ids(user, ids)) != len(ids):
            raise Forbidden()
        devs = db.scalars(select(Device).where(Device.id.in_(ids))).all()
        previews = []
        if cr.kind == "firmware":
            from .db import FirmwareImage
            img = db.get(FirmwareImage, cr.firmware_id) if cr.firmware_id else None
            channel = json.loads(cr.variables or "{}").get("channel", "stable")
            name = img.filename if img else "?"
            for d in devs[:5]:
                fw = get_profile(d.device_type).firmware or {}
                method = fw.get("method")
                if method == "routeros" and img is None:
                    steps = ["# respaldo previo", f"/system package update set channel={channel}",
                             "/system package update check-for-updates once",
                             "/system package update install" if cr.reload else "/system package update download"]
                elif method == "routeros":
                    steps = ["# respaldo previo", "# espacio libre (free-hdd-space)", f"# SFTP {name} -> / (tamaño verificado)"] + (["/system reboot"] if cr.reload else [])
                elif method == "airos":
                    steps = ["# respaldo previo", "# espacio libre (df -k /tmp)", f"# SCP {name} -> /tmp/fwupdate.bin (tamaño verificado)",
                             "# suma SHA-256 o MD5 calculada en el equipo"] + (["fwupdate -m"] if cr.reload else [])
                elif method == "edgeos":
                    steps = ["# respaldo previo", "# espacio libre (df -k)", f"# SCP {name} -> /tmp/{name}",
                             "# suma SHA-256 o MD5 calculada en el equipo", f"add system image /tmp/{name}"] + (["reboot"] if cr.reload else [])
                else:
                    steps = ["# respaldo previo", f"# espacio libre (dir {fw.get('fs', '?')})", f"# SCP {name} -> {fw.get('fs', '?')} (verificación MD5)"]
                    steps += [c.format(file=name) for c in fw.get("boot", []) + fw.get("exec", [])]
                    if cr.reload:
                        steps.append(fw.get("reload", "reload"))
                previews.append((d.name, "\n".join(steps)))
        for d in devs[:5] if cr.kind != "firmware" else []:
            try:
                previews.append((d.name, "\n".join(services.render_commands(cr.body, d,
                                                                            json.loads(cr.variables or "{}")))))
            except Exception as e:  # noqa: BLE001
                previews.append((d.name, f"ERROR de plantilla: {e}"))
    example = services.example_addresses((cr.body or "") + " " + (cr.variables or ""))
    with SessionLocal() as db:
        rdevs = list(db.scalars(select(Device).where(Device.id.in_(ids))))
        risks = services.lockout_risks(cr.body, [(d, d.credential)[0] for d in rdevs]) if cr.kind != "firmware" else []
    can_review = perms.has(user, "approve") and (
        cr.requested_by != user.username or get_setting("allow_self_approval", "1") == "1")
    kind_label = (_("Firmware") if cr.kind == "firmware" else _("Reversión") if cr.is_rollback
                  else _("Corrección de cumplimiento") if cr.title.startswith(("Corrección", "Corregir")) else _("Configlet"))
    vend = {d.id: d.device_type for d in devs}
    from . import impact
    try:  # qué queda sin servicio si se reinicia o se apagan puertos (mapa LLDP/CDP); nunca impide ver la solicitud
        imp = impact.for_change(cr, user)
    except Exception:  # noqa: BLE001
        log.exception("análisis de impacto de #%s", cr_id)
        imp = None
    fw = None
    if cr.kind == "firmware":
        from . import firmware as fwmod
        fw = fwmod.page_info(cr)
    return render(request, "change.html", user, cr=cr, devices=devs, previews=previews, can_review=can_review, fw=fw,
                  kind_label=kind_label, vend=vend, example=example, risks=risks, imp=imp,
                  prev_desc=json.loads(cr.variables or "{}").get("_prev_desc") or {},
                  default_run=now().replace(hour=23, minute=0, second=0, microsecond=0))


def review_change(user: User, cr_id: int, decision: str, comment: str, run_at=None) -> tuple[bool, str]:
    """Aprueba o rechaza una solicitud de cambio (web y app). (hecho, mensaje para el usuario). Con run_at, la aprobada se
    ejecuta a esa hora (services.run_due_changes, cada minuto)."""
    with SessionLocal() as db:
        cr = db.get(ChangeRequest, cr_id)
        if cr is None:
            return False, _("La solicitud no existe")
        if cr.status != "pending":
            return False, _("La solicitud ya fue revisada")
        if cr.requested_by == user.username and get_setting("allow_self_approval", "1") != "1":
            return False, _("No puede aprobar sus propias solicitudes (ver Ajustes)")
        bad = services.example_addresses((cr.body or "") + " " + (cr.variables or ""))
        risks = []
        if decision == "approve" and cr.kind != "firmware":
            devs = list(db.scalars(select(Device).where(Device.id.in_(json.loads(cr.device_ids or "[]")))))
            from . import units
            for d in devs:
                blocked = units.change_block(db, cr, d)
                if blocked:
                    return False, blocked
            risks = services.lockout_risks(cr.body, [(d, d.credential)[0] for d in devs])
        if risks:
            return False, _("No se puede aprobar:") + " " + " ".join(risks)
        if decision == "approve" and bad:
            return False, _f("No se puede aprobar: los comandos usan direcciones de ejemplo ({0}) que no existen en ninguna red. Recházala y crea una con las direcciones reales.", ", ".join(bad))
        if decision != "approve" and not (comment or "").strip():
            return False, _("Escribe por qué se rechaza: así quien la pidió sabe qué cambiar.")
        cr.status = "approved" if decision == "approve" else "rejected"
        cr.reviewed_by, cr.review_comment = user.username, comment
        later = decision == "approve" and run_at is not None and run_at > now()
        cr.run_at = run_at if later else None
        db.commit()
        status = cr.status
    if status == "approved" and later:
        return True, _f("Solicitud aprobada: se ejecutará {0}.", run_at.strftime("%d-%m-%Y %H:%M"))
    if status == "approved":
        services.jobs.submit(services.execute_change_request, cr_id)
        return True, _("Solicitud aprobada: ejecutándose en segundo plano")
    return True, _("Solicitud rechazada")


@app.post("/changes/{cr_id}/review")
async def change_review(request: Request, cr_id: int):
    user = require(request, "admin")
    form = await request.form()
    decision = form.get("decision") or ""
    imp, run_at = None, None
    if decision == "approve":
        from . import impact
        with SessionLocal() as db:
            cr = db.get(ChangeRequest, cr_id)
            try:
                imp = impact.for_change(cr, user) if cr is not None else None
            except Exception:  # noqa: BLE001
                imp = None
        if imp and imp["level"] in ("high", "medium") and form.get("ack_impact") != "on":
            flash(request, _("Primero marque «Leí el impacto»."), "error")
            return go(f"/changes/{cr_id}")
        if form.get("when") == "later" and form.get("run_at"):
            try:
                run_at = datetime.fromisoformat(form["run_at"])
            except ValueError:
                flash(request, _("La hora no es válida."), "error")
                return go(f"/changes/{cr_id}")
            if run_at <= now():
                flash(request, _("Elija una hora futura para ejecutarla."), "error")
                return go(f"/changes/{cr_id}")
    ok, msg = review_change(user, cr_id, decision, form.get("comment") or "", run_at)
    if ok:
        from . import impact
        detail = f"#{cr_id}" + (f" · {impact.audit_text(imp)}" if imp else "") + (f" · a las {run_at:%Y-%m-%d %H:%M}" if run_at else "")
        log_action(request, user, "change_approved" if decision == "approve" else "change_rejected", detail)
    if ok:
        flash(request, msg)
    else:
        flash(request, msg, "error")
    return go(f"/changes/{cr_id}")


# --------------------------------------------------------------------------- cumplimiento
FIXLIST_MAX = 60  # en «Corregir en N equipos…», con más equipos la lista se pide al abrir el cuadro


class _Fails(list):
    """Infracciones de una regla: lleva las primeras FIXLIST_MAX, pero su largo (|length en la plantilla) es el total."""
    def __init__(self, total: int):
        super().__init__()
        self.total = total

    def __len__(self):
        return self.total


@app.get("/compliance")
def compliance(request: Request, page: int = 1, per: int = 15):
    user = require(request)
    with SessionLocal() as db:
        policies = db.scalars(select(Policy).order_by(Policy.name)).all()
        for p in policies:
            p.rules  # carga la relación antes de cerrar la sesión
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        scope = device_scope(user)
        retired = set(db.scalars(select(Device.id).where(Device.retired_at.is_not(None))))  # fuera de lo activo
        # contado en la base de datos, con el ámbito del usuario y sin los retirados en la propia consulta: con miles de
        # equipos, traer cada resultado (y cada infracción con su equipo, regla y política) para sumarlo aquí tardaba
        # segundos con varios usuarios a la vez (prueba de carga, 2.44)
        def visible(stmt):
            if retired:
                stmt = stmt.where(ComplianceResult.device_id.not_in(list(retired)))
            return stmt if scope is None else stmt.where(ComplianceResult.device_id.in_(list(scope) or [0]))
        sev_of = {r.id: r.severity for p in policies for r in p.rules}
        fixable = {r.id for p in policies for r in p.rules if r.remediation}
        pstat = {p.id: {"ok": 0, "critical": 0, "major": 0, "minor": 0, "fix": 0} for p in policies}
        n_pass = n_all = 0
        fail_n: dict[int, int] = {}
        for pid, rid, passed, n in db.execute(visible(
                select(ComplianceResult.policy_id, ComplianceResult.rule_id, ComplianceResult.passed, func.count())
                .group_by(ComplianceResult.policy_id, ComplianceResult.rule_id, ComplianceResult.passed))):
            st = pstat.setdefault(pid, {"ok": 0, "critical": 0, "major": 0, "minor": 0, "fix": 0})
            n_all += n
            if passed:
                st["ok"] += n
                n_pass += n
            else:
                st[sev_of.get(rid, "major") if sev_of.get(rid) in ("critical", "major") else "minor"] += n
                st["fix"] += n if rid in fixable else 0
                fail_n[rid] = fail_n.get(rid, 0) + n
        # infracciones de cada regla: solo las primeras FIXLIST_MAX (nombres a la vista y «Corregir» sin pedirlas)
        rn = func.row_number().over(partition_by=ComplianceResult.rule_id, order_by=ComplianceResult.device_id).label("rn")
        sub = visible(select(ComplianceResult.id, ComplianceResult.device_id, ComplianceResult.rule_id, Device.name, rn)
                      .join(Device, Device.id == ComplianceResult.device_id)
                      .where(ComplianceResult.passed.is_(False))).subquery()
        fails_by_rule: dict[int, _Fails] = {}
        for f in db.execute(select(sub).where(sub.c.rn <= FIXLIST_MAX).order_by(sub.c.rule_id, sub.c.rn)):
            fails_by_rule.setdefault(f.rule_id, _Fails(fail_n.get(f.rule_id, 0))).append(
                {"id": f.id, "device_id": f.device_id, "rule_id": f.rule_id, "device": {"name": f.name}})
        # «Señal»: mapa equipo × política (% de reglas cumplidas) y cuántos equipos cumplen todo
        cell = {(d, pid): (ok, tot) for d, pid, ok, tot in db.execute(visible(
            select(ComplianceResult.device_id, ComplianceResult.policy_id,
                   func.sum(case((ComplianceResult.passed.is_(True), 1), else_=0)), func.count())
            .group_by(ComplianceResult.device_id, ComplianceResult.policy_id)))}
        per_dev: dict[int, list] = {}
        for (d, _pid), (ok, tot) in cell.items():
            acc = per_dev.setdefault(d, [0, 0])
            acc[0] += ok or 0
            acc[1] += tot
        dev_ids = sorted(per_dev)
        devs = {d.id: d for d in db.execute(select(Device.id, Device.name, Device.device_type).where(Device.id.in_(dev_ids or [0])))}
        matrix = [(devs[d], [round(100 * (cell[(d, p.id)][0] or 0) / cell[(d, p.id)][1]) if (d, p.id) in cell else None
                             for p in policies]) for d in dev_ids if d in devs]
        matrix.sort(key=lambda row: row[0].name)
        vend = {d.id: d.device_type
                for d in devs.values()}
        # el mapa equipo × política, como Dispositivos: con muchos equipos se pagina en el servidor
        mshown = len(matrix)
        mpaged = mshown > BIG_LIST
        per = per if per in (15, 25, 50, 100) else 15
        mpages = max(1, -(-mshown // per))
        page = min(max(page, 1), mpages)
        if mpaged:
            matrix = matrix[(page - 1) * per:page * per]
        last_audit = db.scalar(select(func.max(ComplianceResult.checked_at)))
    pct = round(100 * n_pass / n_all) if n_all else None
    return render(request, "compliance.html", user, policies=policies, groups=groups, fails_by_rule=fails_by_rule,
                  devices_checked=len(per_dev), devices_ok=sum(1 for ok, tot in per_dev.values() if ok == tot),
                  matrix=matrix, pstat=pstat, pct=pct, last_audit=last_audit, vend=vend, fixlist_max=FIXLIST_MAX,
                  mpaged=mpaged, page=page, pages=mpages, per=per, shown=mshown)


@app.get("/compliance/rules/{rid}/fails")
def compliance_rule_fails(request: Request, rid: int):
    """Equipos que incumplen una regla (id del resultado y nombre), para «Corregir en N equipos…» con muchos equipos."""
    user = require(request)
    scope = device_scope(user)
    with SessionLocal() as db:
        rows = db.execute(select(ComplianceResult.id, ComplianceResult.device_id, Device.name)
                          .join(Device, Device.id == ComplianceResult.device_id)
                          .where(ComplianceResult.rule_id == rid, ComplianceResult.passed.is_(False),
                                 Device.retired_at.is_(None)).order_by(Device.name)).all()
    return JSONResponse([[r.id, r.name] for r in rows if scope is None or r.device_id in scope])


@app.post("/compliance/policies")
async def policy_save(request: Request):
    user = require(request, "admin")
    form = await request.form()
    with SessionLocal() as db:
        pid = int(form.get("id") or 0)
        p = db.get(Policy, pid) if pid else Policy()
        p.name, p.description = form["name"].strip(), form.get("description")
        p.device_type_filter = form.get("device_type_filter") or None
        p.group_id = int(form["group_id"]) if form.get("group_id") else None
        p.enabled = form.get("enabled", "on") == "on"
        if not pid:
            db.add(p)
        db.commit()
        pid = p.id
    log_action(request, user, "policy_save", form["name"])
    return go(f"/compliance/policies/{pid}")


@app.get("/compliance/policies/new")
def policy_new(request: Request):
    """«Nueva política» en un panel lateral (prototipo)."""
    user = require(request, "admin")
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        devs = [d for d in db.scalars(select(Device).where(Device.retired_at.is_(None)).order_by(Device.name)) if services.latest_version(db, d.id)]
        types = [d.device_type for d in db.scalars(select(Device).where(Device.retired_at.is_(None)))]
    return render(request, "policy.html", user, p=None, groups=groups, test_devices=devs, types=types)


@app.post("/compliance/policies/save-all")
async def policy_save_all(request: Request):
    """Guarda la política y todas sus reglas de una vez (editor del prototipo): crea, cambia y quita reglas."""
    user = require(request, "admin")
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        flash(request, _("La política necesita un nombre"), "error")
        return go("/compliance")
    with SessionLocal() as db:
        pid = int(form.get("id") or 0)
        p = db.get(Policy, pid) if pid else Policy()
        p.name, p.description = name, form.get("description") or None
        p.device_type_filter = form.get("device_type_filter") or None
        p.group_id = int(form["group_id"]) if form.get("group_id") else None
        if not pid:
            p.enabled = True
            db.add(p)
            db.flush()
        keep = set()
        ids, names, kinds = form.getlist("rule_id"), form.getlist("rule_name"), form.getlist("rule_kind")
        sevs, pats, fixes = form.getlist("rule_sev"), form.getlist("rule_pattern"), form.getlist("rule_fix")
        for i, rname in enumerate(names):
            pat = pats[i] if i < len(pats) else ""
            if not rname.strip() and not pat.strip():
                continue
            try:
                re.compile(pat, re.M)
            except re.error as e:
                db.rollback()
                flash(request, _f("Regla «{0}»: patrón no válido ({1})", rname or i + 1, e), "error")
                return go(f"/compliance/policies/{pid}" if pid else "/compliance")
            rid = int(ids[i]) if i < len(ids) and ids[i].isdigit() else 0
            r = db.get(Rule, rid) if rid else None
            if r is None or r.policy_id != p.id:
                r = Rule(policy_id=p.id)
                db.add(r)
            r.name, r.pattern = rname.strip() or pat[:60], pat
            r.kind = kinds[i] if i < len(kinds) and kinds[i] in ("must_contain", "must_not_contain") else "must_contain"
            r.severity = sevs[i] if i < len(sevs) and sevs[i] in ("critical", "major", "minor") else "major"
            r.remediation = (fixes[i] if i < len(fixes) else "").strip() or None
            db.flush()
            keep.add(r.id)
        for r in list(p.rules):
            if r.id not in keep:
                db.delete(r)
        db.commit()
        pid = p.id
    log_action(request, user, "policy_save", name)
    flash(request, _("Política guardada. Se auditará en la próxima ejecución."))
    return go("/compliance")


@app.get("/compliance/policies/{pid}")
def policy_detail(request: Request, pid: int):
    user = require(request)
    with SessionLocal() as db:
        p = db.get(Policy, pid)
        p.rules  # carga la relación antes de cerrar la sesión
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        scope = device_scope(user)
        devs = [d for d in db.scalars(select(Device).where(Device.retired_at.is_(None)).order_by(Device.name))
                if (scope is None or d.id in scope) and (not p.device_type_filter or re.search(p.device_type_filter, d.device_type))]
        types = [d.device_type for d in db.scalars(select(Device).where(Device.retired_at.is_(None)))]
    return render(request, "policy.html", user, p=p, groups=groups, test_devices=devs, types=types)


@app.post("/compliance/policies/{pid}/delete")
def policy_delete(request: Request, pid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        p = db.get(Policy, pid)
        db.delete(p)
        db.commit()
    log_action(request, user, "policy_delete", p.name)
    return go("/compliance")


@app.post("/compliance/policies/{pid}/rules")
async def rule_add(request: Request, pid: int):
    user = require(request, "admin")
    form = await request.form()
    try:
        re.compile(form["pattern"], re.MULTILINE)
    except re.error as e:
        flash(request, _f("Regex inválida: {0}", e), "error")
        return go(f"/compliance/policies/{pid}")
    with SessionLocal() as db:
        db.add(Rule(policy_id=pid, name=form["name"], kind=form["kind"], pattern=form["pattern"],
                    severity=form.get("severity", "major"), remediation=form.get("remediation") or None))
        db.commit()
    log_action(request, user, "rule_add", f"policy={pid} {form['name']}")
    return go(f"/compliance/policies/{pid}")


@app.post("/compliance/rules/{rid}/delete")
def rule_delete(request: Request, rid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        r = db.get(Rule, rid)
        pid = r.policy_id
        db.delete(r)
        db.commit()
    log_action(request, user, "rule_delete", str(rid))
    return go(f"/compliance/policies/{pid}")


@app.post("/compliance/run")
def compliance_run(request: Request):
    user = require(request, "operator")

    ids = filter_ids(user, services.device_ids())

    def _all():
        for i in ids:
            services.run_compliance(i)
    services.jobs.submit(_all)
    log_action(request, user, "compliance_run_all")
    flash(request, _("Auditoría de cumplimiento lanzada para todos los equipos"))
    return go("/compliance")


@app.post("/compliance/remediate/{result_id}")
def compliance_remediate(request: Request, result_id: int):
    user = require(request, "operator")
    with SessionLocal() as db:
        r = db.get(ComplianceResult, result_id)
        if not r or not r.rule.remediation:
            flash(request, _("La regla no tiene comandos de corrección"), "error")
            return go("/compliance")
        check_device(user, r.device_id)
        title = f"Corrección '{r.rule.name}' en {r.device.name}"
        body, dev_id = r.rule.remediation, r.device_id
    cr_id = _create_cr(user, title, body, {}, [dev_id])
    return go(f"/changes/{cr_id}")


@app.post("/compliance/remediate-rule")
async def compliance_remediate_rule(request: Request):
    """«Corregir en N equipos…»: una solicitud de cambio por cada equipo marcado que incumple la regla."""
    user = require(request, "operator")
    form = await request.form()
    ids = [int(x) for x in form.getlist("result_id") if str(x).isdigit()]
    scope = device_scope(user)
    fixes = []
    with SessionLocal() as db:
        for rid in ids:
            r = db.get(ComplianceResult, rid)
            if not r or r.passed or not r.rule or not r.rule.remediation or (scope is not None and r.device_id not in scope):
                continue
            fixes.append((f"Corrección '{r.rule.name}' en {r.device.name}", r.rule.remediation, r.device_id))
    if not fixes:
        flash(request, _("Marca al menos un equipo con corrección pendiente"), "error")
        return go("/compliance")
    created = [_create_cr(user, title[:200], body, {}, [dev_id]) for title, body, dev_id in fixes]
    flash(request, _f("Se crearon {0} solicitudes de corrección", len(created)) if len(created) != 1
          else _("Se creó la solicitud de corrección"))
    return go(f"/changes/{created[0]}" if len(created) == 1 else "/changes?status=pending")


@app.post("/compliance/remediate-policy")
async def compliance_remediate_policy(request: Request):
    """«Corregir N»: una solicitud de cambio por equipo con todas las correcciones de sus infracciones de la política."""
    user = require(request, "operator")
    form = await request.form()
    pid = int(form.get("policy_id") or 0)
    only = int(form.get("device_id") or 0)
    rules = {int(x) for x in form.getlist("rule_id") if str(x).isdigit()}
    back = form.get("next") or "/compliance"
    back = back if back.startswith("/") and not back.startswith("//") else "/compliance"
    scope = device_scope(user)
    per_dev: dict[int, list] = {}
    with SessionLocal() as db:
        for r in db.scalars(select(ComplianceResult).where(ComplianceResult.policy_id == pid,
                                                             ComplianceResult.passed.is_(False))):
            if (only and r.device_id != only) or (scope is not None and r.device_id not in scope):
                continue
            if r.rule and r.rule.remediation and (not rules or r.rule_id in rules):
                per_dev.setdefault(r.device_id, []).append((r.rule.name, r.rule.remediation.strip(), r.device.name,
                                                            r.policy.name))
    if not per_dev:
        flash(request, _("No hay infracciones con comandos de corrección en esta política"), "error")
        return go(back)
    created = []
    for dev_id, fixes in per_dev.items():
        names = ", ".join(n for n, *_x in fixes)
        title = f"Corrección de {len(fixes)} reglas de '{fixes[0][3]}' en {fixes[0][2]}"
        created.append(_create_cr(user, title[:200], "\n".join(body for _n, body, *_x in fixes), {}, [dev_id]))
        log_action(request, user, "remediate_policy", f"politica={pid} equipo={dev_id}: {names}"[:500])
    flash(request, _f("Se crearon {0} solicitudes de corrección", len(created)) if len(created) != 1
          else _("Se creó la solicitud de corrección"))
    return go(f"/changes/{created[0]}" if len(created) == 1 else "/changes?status=pending")


# --------------------------------------------------------------------------- corrección automática (app/autofix.py)
@app.get("/compliance/autofix")
def autofix_view(request: Request):
    user = require(request)
    from . import autofix, verified
    vmap = verified.all_of("rule")
    scope = device_scope(user)
    with SessionLocal() as db:
        policies = db.scalars(select(Policy).options(selectinload(Policy.rules)).order_by(Policy.name)).all()
        rows = []
        for p in policies:
            states = [autofix.rule_state(r, vmap) for r in p.rules]
            rows.append((p, states.count("on"), sum(1 for x in states if x in ("on", "off", "changed")),
                         states.count("changed"), autofix.window_text(p), autofix.in_window(p),
                         autofix.owner(db, p)[1] if p.autofix else None))
        rows.sort(key=lambda r: (not (r[0].autofix and r[0].enabled), r[0].name.lower()))
        pend = []
        if not autofix.paused():
            pol = {p.id: p for p in policies}
            rname = {r.id: r.name for p in policies for r in p.rules}
            for dev_id, pid, rids in autofix.pending(db)[:200]:
                if scope is not None and dev_id not in scope:
                    continue
                pend.append((db.get(Device, dev_id), pol[pid], [rname[i] for i in rids if i in rname]))
        runs = [r for r in db.scalars(select(AutoFixRun).order_by(AutoFixRun.id.desc()).limit(500))
                if scope is None or r.device_id in scope]
        alive = set(db.scalars(select(Device.id).where(Device.id.in_({r.device_id for r in runs} or {0}),
                                                       Device.retired_at.is_(None))))
    names = {}
    for r in runs:
        try:
            names[r.id] = json.loads(r.rule_names or "[]")
        except ValueError:
            names[r.id] = []
    return render(request, "autofix.html", user, rows=rows, pend=pend, runs=runs, run_names=names, alive=alive,
                  paused=autofix.paused(), hold_since=now() - autofix.COOLDOWN)


@app.get("/compliance/autofix/policy/{pid}")
def autofix_policy(request: Request, pid: int):
    user = require(request, "admin")
    from . import autofix, verified
    vmap = verified.all_of("rule")
    with SessionLocal() as db:
        p = db.get(Policy, pid)
        if p is None:
            flash(request, _("La política ya no existe"), "error")
            return go("/compliance/autofix")
        p.rules  # carga la relación antes de cerrar la sesión
        problem = autofix.owner(db, p)[1] if p.autofix else None
        rules = [(r, autofix.rule_state(r, vmap), vmap.get(str(r.id), "")) for r in p.rules]
        order = {"on": 0, "changed": 1, "off": 2, "unverified": 3, "nofix": 4}
        rules.sort(key=lambda x: (order[x[1]], x[0].name.lower()))
        fails = dict(db.execute(select(ComplianceResult.rule_id, func.count()).where(
            ComplianceResult.policy_id == pid, ComplianceResult.passed.is_(False)).group_by(ComplianceResult.rule_id)).all())
    days = p.autofix_days if p.autofix_days is not None else autofix.DAYS
    return render(request, "autofix_policy.html", user, p=p, rules=rules, fails=fails, days=days, paused=autofix.paused(),
                  problem=problem, my_scope=device_scope(user) is not None)


@app.post("/compliance/autofix/policy/{pid}")
async def autofix_policy_save(request: Request, pid: int):
    user = require(request, "admin")
    from . import autofix, verified
    form = await request.form()
    vmap = verified.all_of("rule")
    a, b = autofix.parse_hm(form.get("from")), autofix.parse_hm(form.get("to"))
    if bool(a) != bool(b):
        flash(request, _("Indique las dos horas de la ventana (desde y hasta), o ninguna para cualquier hora."), "error")
        return go(f"/compliance/autofix/policy/{pid}")
    days = autofix.clean_days(form.getlist("day"))
    on = form.get("autofix") == "1"
    want = {int(x) for x in form.getlist("rule") if str(x).isdigit()}
    with SessionLocal() as db:
        p = db.get(Policy, pid)
        if p is None:
            flash(request, _("La política ya no existe"), "error")
            return go("/compliance/autofix")
        chosen = []
        for r in p.rules:
            ok = r.id in want and autofix.rule_state(r, vmap) in ("on", "off", "changed")
            r.autofix_sig = autofix.sig(r) if ok else None
            if ok:
                chosen.append(r.name)
        if on and not chosen:
            db.rollback()
            flash(request, _("Elija al menos una regla verificada para activar la corrección automática."), "error")
            return go(f"/compliance/autofix/policy/{pid}")
        if on and not days:
            db.rollback()
            flash(request, _("Elija al menos un día de la ventana."), "error")
            return go(f"/compliance/autofix/policy/{pid}")
        was = p.autofix
        p.autofix, p.autofix_days, p.autofix_from, p.autofix_to = on, days, a, b
        if on:  # queda a su nombre: solo corrige los equipos que él ve, y mientras conserve la función
            p.autofix_by = user.username
        db.commit()
        name, win = p.name, autofix.window_text(p)
    scope = device_scope(user)
    state = "activada" if on else "apagada"
    log_action(request, user, "autofix_policy", f"{name}: {state} · {win} · reglas: {', '.join(chosen) or '—'}"[:4000])
    if on:
        flash(request, _f("Corrección automática activada en «{0}» ({1} reglas).", name, len(chosen))
              + ("" if scope is None else " " + _("Solo corregirá los equipos de sus grupos.")))
        autofix.kick()
    else:
        flash(request, _f("Corrección automática apagada en «{0}».", name) if was else _("Guardado."))
    return go("/compliance/autofix")


@app.post("/compliance/autofix/pause")
async def autofix_pause(request: Request):
    user = require(request, "admin")
    from . import autofix
    form = await request.form()
    on = form.get("on") == "1"
    autofix.set_paused(on)
    log_action(request, user, "autofix_pause" if on else "autofix_resume")
    if not on:
        autofix.kick()
    flash(request, _("Corrección automática en pausa: no se aplicará nada.") if on else _("Corrección automática reanudada."))
    return go("/compliance/autofix")


@app.post("/compliance/autofix/sweep")
def autofix_sweep(request: Request):
    user = require(request, "admin")
    from . import autofix
    if autofix.paused():
        flash(request, _("La corrección automática está en pausa."), "error")
        return go("/compliance/autofix")
    n = len(autofix.pending())
    services.jobs.submit(autofix.sweep)
    log_action(request, user, "autofix_sweep", str(n))
    flash(request, _f("Revisando: {0} equipos por corregir. El resultado aparecerá en el historial.", n) if n
          else _("No hay nada que corregir ahora (dentro de las ventanas)."))
    return go("/compliance/autofix")


@app.post("/compliance/autofix/runs/{run_id}/retry")
def autofix_retry(request: Request, run_id: int):
    user = require(request, "admin")
    from . import autofix
    with SessionLocal() as db:
        run = db.get(AutoFixRun, run_id)
        dev_id = run.device_id if run else None
    if dev_id is None:
        return go("/compliance/autofix")
    check_device(user, dev_id)
    if autofix.retry(run_id):
        log_action(request, user, "autofix_retry", f"#{run_id}")
        autofix.kick()
        flash(request, _("Se volverá a intentar en la próxima revisión."))
    return go("/compliance/autofix")


@app.post("/compliance/rules/test")
async def compliance_rule_test(request: Request):
    """Prueba en vivo de una regla contra la última configuración de un equipo (editor de políticas)."""
    user = require(request, "admin")
    form = await request.form()
    dev_id = int(form.get("device_id") or 0)
    check_device(user, dev_id)
    with SessionLocal() as db:
        ver = services.latest_version(db, dev_id)
        if not ver:
            return JSONResponse({"error": _("El equipo no tiene versiones respaldadas")})
        text = decrypt(ver.content_enc)
    return JSONResponse(services.test_rule(text, form.get("pattern", ""), form.get("kind", "must_contain")))


# --------------------------------------------------------------------------- tareas programadas
@app.get("/schedules")
def schedules(request: Request):
    user = require(request)
    with SessionLocal() as db:
        items = db.scalars(select(Schedule).order_by(Schedule.name)).all()
        for s in items:
            s.group  # carga la relación antes de cerrar la sesión
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        configlets = db.scalars(select(Configlet).order_by(Configlet.name)).all()
    jobs = {j.id: j.next_run_time for j in scheduler.scheduler.get_jobs()}
    # tareas con un configlet que reinicia: qué queda sin servicio (app/impact.py) con los equipos a los que aplica
    from . import impact
    imps = {}
    rebooting = {c.id: c for c in configlets if impact.REBOOT.search(c.body or "")}
    if rebooting and any(s.action == "configlet" and s.configlet_id in rebooting for s in items):
        try:
            g = impact._graph()
            with SessionLocal() as db:
                alldevs = list(db.scalars(select(Device).where(Device.retired_at.is_(None))))
            for s in items:
                c = rebooting.get(s.configlet_id) if s.action == "configlet" else None
                if c is None:
                    continue
                ids = [d.id for d in alldevs if (not s.group_id or d.group_id == s.group_id)
                       and (not c.device_type_filter or re.search(c.device_type_filter, d.device_type))]
                imps[s.id] = impact.analyze(g, ids, user=user) if ids else None
        except Exception:  # noqa: BLE001
            log.exception("análisis de impacto de las tareas")
    from . import cronutil
    sf = {"name": _(SCHEDULE_NAMES["backup"]), "action": "backup", "group_id": None, "configlet_id": None,
          **cronutil.to_form("0 2 * * *")}
    return render(request, "schedules.html", user, items=items, groups=groups, configlets=configlets, jobs=jobs,
                  DAYS=cronutil.DAYS, FREQS=cronutil.FREQS, ACTIONS=SCHEDULE_ACTIONS, sf=sf,
                  cfl_names={c.id: c.name for c in configlets}, imps=imps)


SCHEDULE_ACTIONS = {"backup": N_("Respaldo de configuración"), "compliance": N_("Auditoría de cumplimiento"),
                    "cve": N_("Escaneo de vulnerabilidades"), "configlet": N_("Ejecutar configlet"),
                    "report_email": N_("Informes por correo"), "system_backup": N_("Copia de recuperación")}
# nombre propuesto en «Nueva tarea» para cada acción (con su horario por omisión: respaldo a diario, el resto semanal)
# sin la frecuencia en el nombre: la decide el formulario («Copia de recuperación semanal» de lunes a viernes no lo era)
SCHEDULE_NAMES = {"backup": N_("Respaldo de configuración"), "compliance": N_("Auditoría de cumplimiento"),
                  "cve": N_("Búsqueda de CVE"), "configlet": N_("Configlet programado"),
                  "report_email": N_("Informes por correo"), "system_backup": N_("Copia de recuperación")}


@app.get("/schedules/new")
def schedule_new_form(request: Request, action: str = "backup"):
    """«Nueva tarea» en un panel lateral (prototipo); por omisión, un respaldo nocturno a las 02:00."""
    user = require(request, "admin")
    from . import cronutil
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        configlets = db.scalars(select(Configlet).order_by(Configlet.name)).all()
    act = action if action in SCHEDULE_ACTIONS else "backup"
    sf = {"name": _(SCHEDULE_NAMES[act]), "action": act, "group_id": None, "configlet_id": None,
          **cronutil.to_form("0 2 * * *" if act == "backup" else "0 8 * * 1")}
    return render(request, "schedule_edit.html", user, sf=sf, sid=None, groups=groups, configlets=configlets,
                  DAYS=cronutil.DAYS, FREQS=cronutil.FREQS, NAMES={k: _(v) for k, v in SCHEDULE_NAMES.items()})


@app.get("/schedules/{sid}/edit")
def schedule_edit_form(request: Request, sid: int):
    user = require(request, "admin")
    from . import cronutil
    with SessionLocal() as db:
        s = db.get(Schedule, sid)
        if s is None:
            return go("/schedules")
        sf = {"name": s.name, "action": s.action, "group_id": s.group_id, "configlet_id": s.configlet_id,
              **cronutil.to_form(s.cron)}
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
        configlets = db.scalars(select(Configlet).order_by(Configlet.name)).all()
    return render(request, "schedule_edit.html", user, sf=sf, sid=sid, groups=groups, configlets=configlets,
                  DAYS=cronutil.DAYS, FREQS=cronutil.FREQS)


def _schedule_configlet_error(form) -> str:
    """Una tarea programada solo aplica configlets de configuración sin variables propias (no tiene dónde guardar sus
    valores: quedarían en blanco)."""
    if form.get("action") != "configlet":
        return ""
    if not form.get("configlet_id"):
        return _("Elija el configlet que ejecuta la tarea.")
    with SessionLocal() as db:
        c = db.get(Configlet, int(form["configlet_id"]))
        if c is None:
            return _("Ese configlet ya no existe.")
        if c.kind != "config":
            return _("Las tareas programadas solo aplican configlets de configuración.")
        need = services.template_vars(c.body)
        if need:
            return _f("El configlet «{0}» necesita valores para {1}: una tarea programada no los tiene. Use una solicitud de cambio.",
                      c.name, ", ".join(need))
    return ""


@app.post("/schedules/{sid}/edit")
async def schedule_edit_save(request: Request, sid: int):
    user = require(request, "admin")
    form = await request.form()
    from . import cronutil
    try:
        cron = cronutil.from_form(form)
    except ValueError as e:
        flash(request, _f("Programación inválida: {0}", e), "error")
        return go(f"/schedules/{sid}/edit")
    if err := _schedule_configlet_error(form):
        flash(request, err, "error")
        return go(f"/schedules/{sid}/edit")
    with SessionLocal() as db:
        s = db.get(Schedule, sid)
        if s is None:
            return go("/schedules")
        before = f"{s.name} {s.cron}"
        s.name = (form.get("name") or s.name).strip()
        s.action = form.get("action") or s.action
        s.cron = cron
        s.group_id = int(form["group_id"]) if form.get("group_id") else None
        s.configlet_id = int(form["configlet_id"]) if form.get("configlet_id") else None
        name = s.name
        db.commit()
    scheduler.reload_jobs()
    log_action(request, user, "schedule_edit", f"{before} -> {name} {cron}")
    flash(request, _f("Tarea «{0}» actualizada: {1}", name, cronutil.describe(cron)))
    return go("/schedules")


@app.post("/schedules")
async def schedule_save(request: Request):
    user = require(request, "admin")
    form = await request.form()
    from . import cronutil
    try:
        cron = cronutil.from_form(form)
    except ValueError as e:
        flash(request, _f("Programación inválida: {0}", e), "error")
        return go("/schedules")
    if err := _schedule_configlet_error(form):
        flash(request, err, "error")
        return go("/schedules")
    with SessionLocal() as db:
        db.add(Schedule(name=form["name"], action=form["action"], cron=cron,
                        group_id=int(form["group_id"]) if form.get("group_id") else None,
                        configlet_id=int(form["configlet_id"]) if form.get("configlet_id") else None))
        db.commit()
    scheduler.reload_jobs()
    log_action(request, user, "schedule_create", f"{form['name']} {cron}")
    flash(request, _f("Tarea «{0}» creada: {1}", form['name'], cronutil.describe(cron)))
    return go("/schedules")


@app.post("/schedules/{sid}/{op}")
def schedule_op(request: Request, sid: int, op: str):
    user = require(request, "admin" if op != "run" else "operator")
    with SessionLocal() as db:
        s = db.get(Schedule, sid)
        if op == "delete":
            db.delete(s)
        elif op == "toggle":
            s.enabled = not s.enabled
        db.commit()
    if op == "run":
        services.jobs.submit(scheduler.run_schedule, sid)
        flash(request, _("Tarea lanzada"))
    scheduler.reload_jobs()
    log_action(request, user, f"schedule_{op}", str(sid))
    return go("/schedules")


# --------------------------------------------------------------------------- alarmas, vulns, auditoría
EV_SEV = {"crit": ("critical",), "major": ("major", "error"), "minor": ("warning",), "info": ("info",)}


@app.get("/events")
def events(request: Request, sev: str = "", unack: int | None = None, page: int = 1, per: int = 15, cat: str = ""):
    """Alarmas y eventos (prototipo): chips por severidad con recuento, «Sin reconocer / Todas» y cola."""
    from .web import _event_title
    user = require(request)
    if unack is None:
        unack = 1  # como el prototipo: se abre en «Sin reconocer»
    with SessionLocal() as db:
        base = select(Event)
        if unack:
            base = base.where(Event.acknowledged.is_(False))
        scope = device_scope(user)
        if scope is not None:  # eventos de sus equipos (los globales solo los ven usuarios sin restricción)
            base = base.where(Event.device_id.in_(scope))
        from . import nbwatch
        nb_cats = (nbwatch.CAT_NEW, nbwatch.CAT_LOST)
        nb_n = db.scalar(select(func.count()).select_from(base.where(Event.category.in_(nb_cats)).subquery())) or 0
        if cat == "vecinos":
            base = base.where(Event.category.in_(nb_cats))
        counts = {k: 0 for k in EV_SEV}
        sub = base.subquery()
        for sv, n in db.execute(select(sub.c.severity, func.count()).group_by(sub.c.severity)).all():
            for k, vals in EV_SEV.items():
                if sv in vals:
                    counts[k] += n
        total = sum(counts.values())
        stmt = base.order_by(Event.id.desc())
        if sev in EV_SEV:
            stmt = stmt.where(Event.severity.in_(EV_SEV[sev]))
        elif sev:  # compatibilidad con enlaces antiguos (?sev=critical)
            stmt = stmt.where(Event.severity == sev)
        per = per if per in (15, 25, 50, 100) else 15  # 15 por omisión; el tamaño va en el enlace, no se guarda
        shown = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
        pages = max(1, -(-shown // per))
        page = min(max(page, 1), pages)
        items = db.scalars(stmt.offset((page - 1) * per).limit(per)).all()
        from .db import NeighborState
        nbs = {r.event_id: r.id for r in db.scalars(select(NeighborState).where(NeighborState.event_id.in_([e.id for e in items])))}
        for e in items:
            e.device.name if e.device else None  # carga la relación antes de cerrar la sesión
            e.title = _event_title(e)
            e.nb = nbs.get(e.id)
            e.sub = (e.message or "").splitlines()[1] if e.category in nb_cats and len((e.message or "").splitlines()) > 1 else ""
        open_n = db.scalar(select(func.count(Event.id)).where(Event.acknowledged.is_(False),
                                                              *([Event.device_id.in_(scope)] if scope is not None else []))) or 0
    return render(request, "events.html", user, items=items, sev=sev, unack=unack, page=page, per=per, shown=shown, pages=pages, counts=counts,
                  total=total, open_n=open_n, min_sev=get_setting("alert_min_severity", "warning"), cat=cat, nb_n=nb_n,
                  nb_interval=nbwatch.interval_min(), nb_reads=nbwatch.cfg()["reads"])


@app.post("/events/ack")
async def events_ack(request: Request):
    from . import kb
    user = require(request, "operator")
    form = await request.form()
    with SessionLocal() as db:
        stmt = select(Event).where(Event.acknowledged.is_(False))
        if form.get("id"):
            stmt = stmt.where(Event.id == int(form["id"]))
        scope = device_scope(user)
        if scope is not None:
            stmt = stmt.where(Event.device_id.in_(scope))
        ids, critical = [], []
        for e in db.scalars(stmt):
            if kb.needs_case(e, user):  # se cierra desde la base de conocimiento, con su caso o un enlace
                critical.append(e.id)
                continue
            e.acknowledged = True
            ids.append(e.id)
        db.commit()
    if form.get("id") and critical:
        return go(f"/kb/close/{critical[0]}")
    if critical:
        msg = N_("{0} alarmas críticas no se cerraron: cada una necesita su caso o un enlace a uno existente. Ciérrelas una por una.")
        flash(request, _f(msg, len(critical)) if len(critical) > 1 else
              _("Una alarma crítica no se cerró: necesita su caso o un enlace a uno existente. Ciérrela desde su fila."), "error")
    log_action(request, user, "events_ack", form.get("id") or "all")
    if ids:
        flash(request, _("Alarma reconocida") if len(ids) == 1 else _f("{0} alarmas reconocidas", len(ids)))
        # los ids de «Deshacer» quedan en el servidor: con cientos de alarmas no caben en la cookie de la sesión (nginx
        # rechazaba la respuesta con 502 y se veía «OpenNCCM se está reiniciando»)
        set_setting(f"undo_events_{user.username}", ",".join(map(str, ids[:20000])))
        request.session["undo"] = {"url": "/events/unack", "ids": "saved"}
    return go(request.headers.get("referer") or "/events")


@app.get("/events/ack")
@app.get("/events/unack")
def events_ack_get(request: Request):
    """Una recarga del navegador (por ejemplo, tras la página «se está reiniciando») llega con GET: a la lista."""
    require(request)
    return go("/events")


@app.post("/events/unack")
async def events_unack(request: Request):
    """«Deshacer» del aviso flotante: vuelve a dejar sin reconocer las alarmas recién reconocidas."""
    user = require(request, "operator")
    form = await request.form()
    raw = form.get("ids") or ""
    if raw == "saved":  # los de la última «Reconocer», guardados en el servidor
        raw = get_setting(f"undo_events_{user.username}", "")
        set_setting(f"undo_events_{user.username}", "")
    ids = [int(x) for x in raw.split(",") if x.strip().isdigit()][:20000]
    n = 0
    scope = device_scope(user)
    with SessionLocal() as db:
        for k in range(0, len(ids), 500):  # de a 500: SQLite no acepta miles de valores en un mismo IN
            stmt = select(Event).where(Event.id.in_(ids[k:k + 500]), Event.acknowledged.is_(True))
            if scope is not None:
                stmt = stmt.where(Event.device_id.in_(scope))
            for e in db.scalars(stmt):
                e.acknowledged = False
                n += 1
        db.commit()
    log_action(request, user, "events_unack", str(n))
    flash(request, _("Se deshizo: la alarma vuelve a estar pendiente") if n == 1
          else _f("Se deshizo: {0} alarmas vuelven a estar pendientes", n))
    return go(request.headers.get("referer") or "/events")


@app.get("/vulns")
def vulns(request: Request, f: str = "all"):
    """Vulnerabilidades agrupadas por CVE (prototipo): KPI, filtros y «explotado activamente» (CISA KEV)."""
    user = require(request)
    kev = services.kev_ids()
    with SessionLocal() as db:
        scope = device_scope(user)
        items = [v for v in db.scalars(select(Vulnerability).order_by(Vulnerability.score.desc().nulls_last())
                                       .limit(5000)) if scope is None or v.device_id in scope][:2000]
        devs = {d.id: d for d in db.scalars(select(Device).where(Device.retired_at.is_(None))) if scope is None or d.id in scope}
        images = db.scalars(select(FirmwareImage).order_by(FirmwareImage.uploaded_at.desc())).all()
        last = max((v.found_at for v in items), default=None)

    from .fwupdates import vkey

    def fixed_image(d):  # imagen cargada para el tipo del equipo con una versión MÁS NUEVA que la instalada
        for img in images:
            try:
                if (not img.device_type_filter or re.search(img.device_type_filter, d.device_type)) \
                        and img.version and (not d.os_version or vkey(img.version) > vkey(d.os_version)):
                    return img
            except re.error:
                continue
        return None

    groups: dict[str, dict] = {}
    for v in items:
        g = groups.setdefault(v.cve_id, {"id": v.cve_id, "score": v.score, "sev": (v.severity or "").lower(),
                                         "desc": v.description or "", "url": v.url, "kev": v.cve_id in kev,
                                         "devs": []})
        if v.device_id in devs and devs[v.device_id] not in g["devs"]:
            g["devs"].append(devs[v.device_id])
    rows = sorted(groups.values(), key=lambda g: (not g["kev"], -(g["score"] or 0), g["id"]))
    for g in rows:
        imgs = {fixed_image(d) for d in g["devs"]} - {None}
        g["img"] = sorted(imgs, key=lambda i: i.filename)[0] if imgs else None
    affected = {d.id: d for g in rows for d in g["devs"]}
    crit = [g for g in rows if g["sev"] == "critical"]
    k = {"crit": len(crit), "crit_devs": len({d.id for g in crit for d in g["devs"]}),
         "kev": sum(1 for g in rows if g["kev"]), "affected": len(affected), "total": len(devs),
         "with_img": sum(1 for d in affected.values() if fixed_image(d))}
    sev_f = {"crit": ("critical",), "major": ("high",), "minor": ("medium", "low")}
    if f == "kev":
        rows = [g for g in rows if g["kev"]]
    elif f in sev_f:
        rows = [g for g in rows if g["sev"] in sev_f[f]]
    return render(request, "vulns.html", user, rows=rows, k=k, f=f, last=last, has_kev=bool(kev))


@app.get("/audit")
def audit_view(request: Request, q: str = ""):
    user = require(request, "admin")
    with SessionLocal() as db:
        stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(1000)
        if q:
            stmt = stmt.where(or_(AuditLog.username.ilike(f"%{q}%"), AuditLog.action.ilike(f"%{q}%"),
                                  AuditLog.detail.ilike(f"%{q}%")))
        items = db.scalars(stmt).all()
    return render(request, "audit.html", user, items=items, q=q)


# --------------------------------------------------------------------------- usuarios
@app.get("/users")
def users(request: Request):
    user = require(request, "admin")
    with SessionLocal() as db:
        items = db.scalars(select(User).order_by(User.username)).all()
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
    gname = {g.id: g.name for g in groups}
    user_groups = {u.id: [gname[g] for g in user_group_ids(u.id) if g in gname] for u in items}
    custom = {u.id: perms.custom(u) is not None for u in items}
    can_push = {u.id: perms.has(u, "push") for u in items}
    return render(request, "users.html", user, items=items, groups=groups, user_groups=user_groups, custom=custom,
                  can_push=can_push)


USERNAME_RE = re.compile(r"^[A-Za-z0-9._@-]{2,64}$")
ROLE_NAMES = {"admin": N_("administrador"), "operator": N_("operador"), "viewer": N_("lector")}


def _active_admins(db, exclude_id: int | None = None) -> int:
    q = select(func.count(User.id)).where(User.role == "admin", User.active.is_(True))
    if exclude_id:
        q = q.where(User.id != exclude_id)
    return db.scalar(q) or 0


def _set_groups(db, uid: int, form):
    db.execute(delete(UserGroup).where(UserGroup.user_id == uid))
    for gid in form.getlist("group_ids"):
        db.add(UserGroup(user_id=uid, group_id=int(gid)))


@app.post("/users")
async def user_create(request: Request):
    """Crear un usuario nuevo (la edición de existentes está en /users/{id}/edit)."""
    user = require(request, "admin")
    form = await request.form()
    username = (form.get("username") or "").strip()
    role = form.get("role") if form.get("role") in ROLES else "viewer"
    if role == "admin" and not user.is_master:
        flash(request, _("Solo el administrador maestro puede crear administradores."), "error")
        return go("/users")
    password = form.get("password") or ""
    if not USERNAME_RE.match(username):
        flash(request, _("Nombre de usuario no válido: 2 a 64 caracteres (letras, números, punto, guion, @)."), "error")
        return go("/users")
    problem = password_problem(password, username)
    if problem:
        flash(request, problem, "error")
        return go("/users")
    if password != form.get("password2", password):
        flash(request, _("Las contraseñas no coinciden."), "error")
        return go("/users")
    with SessionLocal() as db:
        if db.scalars(select(User).where(func.lower(User.username) == username.lower())).first():
            flash(request, _f("Ya existe un usuario llamado «{0}». Para cambiarlo use «Editar» en su fila.", username), "error")
            return go("/users")
        u = User(username=username, role=role, email=form.get("email") or None, active=True,
                 password_hash=hash_password(password))
        u.perms = perms.from_form(user, None, role, form.getlist("perm"), True) if form.get("perms_form") else None
        if u.perms is None and not user.is_master and perms.role_defaults(role) & perms.CRITICAL:
            u.perms = perms.from_form(user, None, role, sorted(perms.role_defaults(role)), True)  # sin las críticas
        db.add(u)
        db.flush()
        _set_groups(db, u.id, form)
        db.commit()
        given = sorted(perms.of(u))
    log_action(request, user, "user_create", f"{username} rol={role} grupos={form.getlist('group_ids')} "
                                             f"permisos={','.join(given)}")
    flash(request, _f("Usuario «{0}» creado con rol {1}. Ya puede ingresar con su contraseña.", username, ROLE_NAMES[role]))
    return go("/users")


@app.get("/users/new")
def user_new_form(request: Request):
    user = require(request, "admin")
    with SessionLocal() as db:
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
    return render(request, "user_edit.html", user, u=None, groups=groups, selected=set(), now=now(),
                  **_perm_ctx(user, None))


@app.get("/users/{uid}/edit")
def user_edit_form(request: Request, uid: int):
    user = require(request, "admin")
    with SessionLocal() as db:
        u = db.get(User, uid)
        if not u:
            return go("/users")
        groups = db.scalars(select(DeviceGroup).order_by(DeviceGroup.name)).all()
    return render(request, "user_edit.html", user, u=u, groups=groups, selected=set(user_group_ids(uid)), now=now(),
                  **_perm_ctx(user, u))


def _perm_ctx(actor, u) -> dict:
    """Lista de funciones para la pantalla del usuario: las que tiene, las de cada rol y cuáles puede tocar quien edita."""
    return {"pcat": perms.catalog_view(), "pdef": perms.defaults_by_role(), "crit": sorted(perms.CRITICAL),
            "have": sorted(perms.of(u) if u is not None else perms.defaults_by_role()["operator"]),
            "is_custom": u is not None and perms.custom(u) is not None,
            "can_crit": bool(actor.is_master), "locked": bool(u is not None and u.is_master and not actor.is_master)}


@app.post("/users/{uid}/edit")
async def user_edit(request: Request, uid: int):
    user = require(request, "admin")
    form = await request.form()
    with SessionLocal() as db:
        u = db.get(User, uid)
        if not u:
            return go("/users")
        if u.is_master and not user.is_master:
            flash(request, _("Al administrador maestro solo lo puede editar él mismo."), "error")
            return go("/users")
        if uid == user.id and not user.is_master:  # nadie se da permisos a sí mismo
            form_role, form_perms = u.role, None
        else:
            form_role, form_perms = form.get("role"), form.getlist("perm") if form.get("perms_form") else None
        role = form_role if form_role in ROLES else u.role
        if (role == "admin") != (u.role == "admin") and not user.is_master:
            flash(request, _("Solo el administrador maestro puede dar o quitar el rol de administrador."), "error")
            return go(f"/users/{uid}/edit")
        active = form.get("active") == "on"
        if u.is_master and uid != user.id and (role != "admin" or not active):  # (uno mismo: el aviso de abajo)
            flash(request, _("El maestro no se bloquea ni deja de ser administrador: pase antes el rol a otro."), "error")
            return go(f"/users/{uid}/edit")
        was_admin = u.role == "admin" and u.active
        if was_admin and (role != "admin" or not active):
            if uid == user.id:
                flash(request, _("No puede quitarse a sí mismo el rol de administrador ni bloquearse."), "error")
                return go(f"/users/{uid}/edit")
            if _active_admins(db, exclude_id=uid) == 0:
                flash(request, _("Debe quedar al menos un administrador activo."), "error")
                return go(f"/users/{uid}/edit")
        changes = []
        password = form.get("password") or ""
        if password:
            problem = password_problem(password, u.username)
            if problem:
                flash(request, problem, "error")
                return go(f"/users/{uid}/edit")
            if password != form.get("password2", password):
                flash(request, _("Las contraseñas no coinciden."), "error")
                return go(f"/users/{uid}/edit")
            u.password_hash = hash_password(password)
            u.session_version = (u.session_version or 0) + 1  # cierra las sesiones abiertas de ese usuario
            u.locked_until, u.failed_logins = None, 0
            changes.append(("contraseña cambiada (sesiones cerradas)", _("contraseña cambiada (sesiones cerradas)")))
        if role != u.role:
            changes.append((f"rol {ROLE_NAMES[role]}", _f("rol {0}", _(ROLE_NAMES[role]))))
        if active != u.active:
            changes.append(("activado", _("activado")) if active else ("bloqueado", _("bloqueado")))
        before = perms.of(u)
        if form_perms is not None and not u.is_master:
            u.perms = perms.from_form(user, u, role, form_perms, False)
        elif role != u.role and not u.is_master:  # cambió el rol sin la lista: las del rol nuevo (críticas, igual)
            u.perms = perms.from_form(user, u, role, sorted(perms.role_defaults(role)), False)
        u.role, u.active, u.email = role, active, form.get("email") or None
        if not u.is_master:
            after = perms.of(u)
            for k in sorted(after - before):
                changes.append((f"+{k}", "+" + _(dict((c[0], c[2]) for c in perms.CATALOG)[k])))
            for k in sorted(before - after):
                changes.append((f"-{k}", "−" + _(dict((c[0], c[2]) for c in perms.CATALOG)[k])))
        if form.get("make_master") == "on" and user.is_master and uid != user.id and active:
            me = db.get(User, user.id)
            me.is_master, u.is_master, u.role, u.perms = False, True, "admin", None
            changes.append(("ahora es el administrador maestro", _("ahora es el administrador maestro")))
        _set_groups(db, uid, form)
        db.commit()
        name = u.username
    log_action(request, user, "user_edit", f"{name}: {', '.join(c[0] for c in changes) or 'sin cambios de rol/clave'} "
                                           f"grupos={form.getlist('group_ids')}")
    flash(request, _f("Usuario «{0}» actualizado ({1}).", name, ", ".join(c[1] for c in changes)) if changes
          else _f("Usuario «{0}» actualizado.", name))
    return go("/users")


@app.post("/users/{uid}/delete")
def user_delete(request: Request, uid: int):
    user = require(request, "admin")
    if uid == user.id:
        flash(request, _("No puede eliminarse a sí mismo."), "error")
        return go("/users")
    with SessionLocal() as db:
        u = db.get(User, uid)
        if u and u.is_master:
            flash(request, _("El administrador maestro no se puede eliminar."), "error")
            return go("/users")
        if u:
            if u.role == "admin" and u.active and _active_admins(db, exclude_id=uid) == 0:
                flash(request, _("No se puede eliminar al último administrador activo."), "error")
                return go("/users")
            name = u.username
            db.delete(u)
            db.commit()
            log_action(request, user, "user_delete", name)
            flash(request, _f("Usuario «{0}» eliminado.", name))
    return go("/users")


@app.post("/users/{uid}/push")
def user_push_toggle(request: Request, uid: int):
    """Interruptor de la lista de usuarios: dar o cortar «Enviar configuraciones» a un usuario al instante."""
    user = require(request, "admin")
    if not user.is_master:
        raise Forbidden()
    with SessionLocal() as db:
        u = db.get(User, uid)
        if u is None or u.is_master:
            return go("/users")
        have = perms.of(u)
        on = "push" not in have
        u.perms = perms.encode(have | {"push"} if on else have - {"push"}, u.role)
        db.commit()
        name = u.username
    log_action(request, user, "user_perms", f"{name}: {'+' if on else '-'}push (interruptor)")
    flash(request, _f("«{0}» ya puede enviar configuraciones a los equipos.", name) if on
          else _f("«{0}» ya no puede enviar configuraciones a los equipos.", name))
    return go("/users")


# --------------------------------------------------------------------------- ajustes
SETTING_KEYS = ["smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_from", "alert_emails",
                "webhook_url", "telegram_token", "telegram_chat_id", "alert_min_severity", "require_approval",
                "allow_self_approval", "notify_compliance", "retention_versions", "cisco_api_client_id",
                "dr_keep", "dr_remote_host", "dr_remote_port", "dr_remote_user", "dr_remote_path",
                "session_idle_minutes", "remember_days", "require_2fa_admins", "console_access", "console_autologin", "cred_view", "update_check",
                "topology_enabled", "topology_types", "topology_romon", "git_enabled", "git_url", "git_branch", "git_user", "git_mask", "org_name", "org_contact", "org_address", "default_lang", "logos_small",
                "ldap_enabled", "ldap_url", "ldap_starttls", "ldap_verify_tls", "ldap_bind_dn", "ldap_base_dn",
                "ldap_user_filter", "ldap_group_admin", "ldap_group_operator", "ldap_group_viewer", "ldap_default_role",
                "oidc_enabled", "oidc_tenant", "oidc_client_id", "oidc_discovery", "oidc_button", "oidc_redirect",
                "oidc_group_admin", "oidc_group_operator", "oidc_group_viewer", "oidc_default_role",
                "zabbix_link", "zabbix_url", "zabbix_verify", "health_alerts", "health_disk_pct", "health_temp_c"]
CHECKBOX_KEYS = ("require_approval", "allow_self_approval", "notify_compliance", "require_2fa_admins",
                 "console_autologin", "update_check", "ldap_enabled", "ldap_starttls", "ldap_verify_tls", "oidc_enabled",
                 "topology_enabled", "topology_romon", "git_enabled", "git_mask", "logos_small", "zabbix_link", "zabbix_verify",
                 "health_alerts")
# valores por defecto cuando el ajuste nunca se guardó
SETTING_DEFAULTS = {"health_alerts": "1", "health_disk_pct": "90", "health_temp_c": "80", "allow_self_approval": "1", "cred_view": "off", "session_idle_minutes": "30", "remember_days": "14", "require_2fa_admins": "0",
                    "console_access": "admin", "console_autologin": "0", "update_check": "1", "topology_enabled": "1", "git_mask": "1", "logos_small": "0", "git_branch": "main",
                    "ldap_verify_tls": "1", "zabbix_verify": "1", "ldap_user_filter": "(&(objectClass=user)(sAMAccountName={username}))"}
SECRET_FORM_KEYS = ["git_token", "smtp_password", "cisco_api_secret", "dr_remote_password", "ldap_bind_password", "oidc_client_secret",
                    "nvd_api_key", "zabbix_token"]
ROLE_KEYS = ("ldap_default_role", "oidc_default_role")


@app.get("/settings")
def settings(request: Request):
    user = require(request, "admin")
    values = {k: get_setting(k, SETTING_DEFAULTS.get(k, "")) for k in SETTING_KEYS}
    for k in SECRET_FORM_KEYS:
        values[f"{k}_set"] = bool(get_setting(k))
    from .config import NVD_API_KEY
    values["nvd_api_key_env"] = bool(NVD_API_KEY)  # la del archivo opennccm.env tiene prioridad
    from .topology import FAMILIES
    from . import assistant
    from . import nbwatch
    return render(request, "settings.html", user, s=values, redirect_uri=_redirect_uri(request), families=FAMILIES,
                  ai=assistant.settings_values(), nb=nbwatch.settings_values())


@app.post("/settings/git-export")
def settings_git_export(request: Request):
    """«Probar y subir todo ahora»: exporta la última versión de todos los equipos con los ajustes guardados."""
    user = require(request, "admin")
    from . import gitexport
    try:
        n, pushed = gitexport.export(None, _("OpenNCCM: exportación completa"))
    except gitexport.GitError as e:
        flash(request, _f("No se pudo subir a Git: {0}", str(e)), "error")
        return go("/settings#git")
    log_action(request, user, "git_export", f"{n} equipos")
    flash(request, _f("Subidos {0} equipos al repositorio Git.", n) if pushed
          else _f("El repositorio Git ya estaba al día ({0} equipos).", n))
    return go("/settings#git")


@app.post("/settings/ldap-test")
async def settings_ldap_test(request: Request):
    """«Probar conexión» con Active Directory, con lo que hay escrito en el formulario (sin guardarlo)."""
    user = require(request, "admin")
    form = await request.form()
    cfg = {k: (form.get(f"ldap_{k}") or "").strip() for k in ("url", "bind_dn", "base_dn", "user_filter",
                                                               "group_admin", "group_operator", "group_viewer", "default_role")}
    cfg["starttls"] = "1" if form.get("ldap_starttls") == "on" else "0"
    cfg["verify_tls"] = "1" if form.get("ldap_verify_tls") == "on" else "0"
    cfg["bind_password"] = form.get("ldap_bind_password") or get_setting("ldap_bind_password", "")
    if not cfg["url"]:
        return JSONResponse({"ok": False, "msg": _("Escriba la dirección del servidor.")})
    try:
        res = extauth.ldap_test(cfg, (form.get("test_user") or "").strip())
    except extauth.ExtAuthError as e:
        return JSONResponse({"ok": False, "msg": str(e)})
    log_action(request, user, "ldap_test", cfg["url"])
    if res == "ok":
        return JSONResponse({"ok": True, "msg": _("Conexión correcta: la cuenta de servicio inició sesión.")})
    if res == "notfound":
        return JSONResponse({"ok": False, "msg": _("Conexión correcta, pero no se encontró ese usuario con el filtro indicado.")})
    _f_, role, n = res.split(":")
    names = {"admin": _("administrador"), "operator": _("operador"), "viewer": _("lector")}
    return JSONResponse({"ok": bool(role), "msg": _f("Usuario encontrado, en {0} grupos. Rol en OpenNCCM: {1}.", n,
                                                      names.get(role, _("sin acceso")))})


@app.post("/settings")
async def settings_save(request: Request):
    user = require(request, "admin")
    form = await request.form()
    # ~70 escrituras en la base: fuera del bucle de eventos, para que una base ocupada (un respaldo masivo, SQLite)
    # no congele todas las demás páginas mientras se guarda
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_settings_apply, request, user, form)


def _settings_apply(request: Request, user, form):
    for k in SETTING_KEYS:
        if k == "require_2fa_admins" and form.get(k) == "on" and not user.totp_enabled:
            # exigirla sin tenerla dejaría a este administrador fuera de todo salvo «Mi cuenta»
            flash(request, _("Para exigir la verificación en dos pasos a los administradores, actívela primero en su propia cuenta (Mi cuenta → Verificación en dos pasos)."), "error")
            continue
        if k in CHECKBOX_KEYS:
            set_setting(k, "1" if form.get(k) == "on" else "0")
        elif k == "remember_days":
            if k not in form:  # formulario sin este campo (otra página o una versión anterior): no se toca
                continue
            v = (form.get(k) or "0").strip()
            set_setting(k, str(min(max(int(v), 0), 30)) if v.isdigit() else "14")
        elif k in ("health_disk_pct", "health_temp_c"):  # límites de los avisos de salud (app/devhealth.py)
            if k not in form:
                continue
            v = (form.get(k) or "").strip()
            lo, hi, dflt = (50, 99, "90") if k == "health_disk_pct" else (40, 120, "80")
            set_setting(k, str(min(max(int(v), lo), hi)) if v.isdigit() else dflt)
        elif k == "session_idle_minutes":
            v = (form.get(k) or "30").strip()
            set_setting(k, str(min(max(int(v), 5), 720)) if v.isdigit() else "30")
        elif k == "default_lang":
            set_setting(k, form.get(k) if form.get(k) in LANGS else "es")
        elif k == "cred_view":  # quién puede ver credenciales (app.credview); sin el campo no se toca
            if k in form:
                set_setting(k, form.get(k) if form.get(k) in ("off", "admin", "operator") else "off")
        elif k == "console_access":  # ahora se decide en Operar › Consola › Acceso; se acepta por compatibilidad
            if k in form:
                set_setting(k, form.get(k) if form.get(k) in ("off", "admin", "operator") else "admin")
        elif k in ROLE_KEYS:
            set_setting(k, form.get(k) if form.get(k) in ROLES else "")
        elif k == "topology_types":
            if "topology_types_form" not in form:  # formulario sin estas casillas: no se toca
                continue
            from .topology import FAMILIES
            sel = [f for f, _l in FAMILIES if f in form.getlist(k)]
            set_setting(k, "" if len(sel) == len(FAMILIES) else ",".join(sel) or "none")  # vacío = todos
        else:
            set_setting(k, (form.get(k) or "").strip())
    if "nb_form" in form:  # Mapa de la red › aviso de vecino nuevo o perdido
        from . import nbwatch
        nbwatch.save_settings(form)
    if "ai_form" in form:  # sección Asistente IA
        from . import assistant
        assistant.save_settings(form)
    clear_settings_cache()
    for k in SECRET_FORM_KEYS:
        if form.get(k):
            set_setting(k, form[k])
    log_action(request, user, "settings_save")
    flash(request, _("Ajustes guardados"))
    return go("/settings")


@app.post("/settings/test-alert")
def settings_test(request: Request):
    require(request, "admin")
    errors = services.send_alert("[OpenNCCM] Prueba de notificación", "Si recibe este mensaje, las alertas funcionan.")
    if errors:
        for e in errors:
            flash(request, e, "error")
    else:
        flash(request, _("Notificación de prueba enviada"))
    return go("/settings")


# --------------------------------------------------------------------------- informes
@app.get("/reports")
def reports_page(request: Request):
    from . import pro
    user = require(request)
    return render(request, "reports.html", user, titles=reports.TITLES, old_netdocs=len(pro.old_netdocs(user)),
                  netdoc_since=pro.NETDOC_PRO_SINCE)


@app.get("/reports/view/{kind}")
def report_view(request: Request, kind: str, days: int = 30):
    """Informe en pantalla (tabla) con enlace de descarga."""
    user = require(request, "admin" if kind == "audit" else "viewer")
    if kind not in reports.TITLES:
        return PlainTextResponse("Informe desconocido", 404)
    header, rows = reports.build(kind, device_scope(user), days)
    return render(request, "report_view.html", user, kind=kind, title=reports.TITLES[kind], header=header,
                  rows=rows, days=days)


@app.get("/reports/{kind}.csv")
def report_csv(request: Request, kind: str, days: int = 30):
    user = require(request, "admin" if kind == "audit" else "viewer")
    if kind not in reports.TITLES:
        return PlainTextResponse("Informe desconocido", 404)
    log_action(request, user, "report", kind)
    header, rows = reports.build(kind, device_scope(user), days)
    return csv_response(kind, reports.to_csv(header, rows))


@app.post("/reports/email")
def report_email(request: Request):
    user = require(request, "admin")
    errors = reports.email_reports(["inventory", "changes", "compliance", "conflicts", "baseline", "eol"])
    for e in errors:
        flash(request, e, "error")
    if not errors:
        flash(request, _("Informes enviados por correo"))
    log_action(request, user, "report_email")
    return go("/reports")


# --------------------------------------------------------------------------- API JSON mínima
@app.get("/api/devices")
def api_devices(request: Request, retired: int = 0):
    """Los equipos en servicio. Con «?retired=1» también los retirados, con «retired», «orig_name» y «orig_host»."""
    user = require(request)
    scope = device_scope(user)
    cond = [] if retired else [Device.retired_at.is_(None)]
    with SessionLocal() as db:
        return [{"id": d.id, "name": d.name, "host": d.host, "type": d.device_type, "model": d.model,
                 **({"retired": d.retired_at is not None, "orig_name": d.orig_name, "orig_host": d.orig_host} if retired else {}),
                 "serial": d.serial, "version": d.os_version, "status": d.last_status,
                 "platform": PROFILE_MAP[d.device_type].label if d.device_type in PROFILE_MAP else d.device_type,
                 "brand": __import__("app.vendorlogos", fromlist=["x"]).key(d.device_type),
                 "last_backup": d.last_backup_at.isoformat() if d.last_backup_at else None}
                for d in db.scalars(select(Device).where(*cond).order_by(Device.name)) if scope is None or d.id in scope]


@app.get("/api/devices/{dev_id}")
def api_device(request: Request, dev_id: int):
    user = require(request)
    check_device(user, dev_id)
    with SessionLocal() as db:
        d = db.get(Device, dev_id)
        if d is None:
            return JSONResponse({"error": "not_found"}, 404)
        return {"id": d.id, "name": d.name, "host": d.host, "port": d.port, "protocol": d.protocol, "type": d.device_type,
                "group": d.group.name if d.group else None, "enabled": d.enabled, "model": d.model, "serial": d.serial,
                "version": d.os_version, "location": d.location, "notes": d.notes, "status": d.last_status,
                "last_error": d.last_error, "last_backup": d.last_backup_at.isoformat() if d.last_backup_at else None,
                "baseline_drift": d.baseline_drift}


@app.get("/api/devices/{dev_id}/versions")
def api_device_versions(request: Request, dev_id: int):
    user = require(request)
    check_device(user, dev_id)
    with SessionLocal() as db:
        return [{"id": v.id, "kind": v.kind, "created_at": v.created_at.isoformat(), "trigger": v.trigger,
                 "user": v.username, "size": v.size, "added": v.added, "removed": v.removed, "label": v.label}
                for v in db.scalars(select(ConfigVersion).where(ConfigVersion.device_id == dev_id)
                                    .order_by(ConfigVersion.id.desc()).limit(500))]


@app.get("/api/devices/{dev_id}/config")
def api_device_config(request: Request, dev_id: int, version: int = 0):
    """Configuración en texto: la última en ejecución, o la versión indicada."""
    user = require(request)
    check_device(user, dev_id)
    with SessionLocal() as db:
        v = db.get(ConfigVersion, version) if version else services.latest_version(db, dev_id)
        if v is None or v.device_id != dev_id:
            return JSONResponse({"error": "not_found"}, 404)
        text = decrypt(v.content_enc)
    log_action(request, user, "api_config_read", f"equipo={dev_id} versión={v.id}")
    return Response(text, media_type="text/plain; charset=utf-8")


@app.post("/api/devices")
async def api_device_create(request: Request):
    """Alta de un equipo (JSON: name, host, device_type y opcionales port, protocol, credential, group, location, notes)."""
    user = require(request, "admin")
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"error": "bad_request", "detail": "Se esperaba un JSON"}, 400)
    name, host, dtype = (str(data.get(k) or "").strip() for k in ("name", "host", "device_type"))
    if not (name and host and dtype in PROFILE_MAP):
        return JSONResponse({"error": "bad_request", "detail": "Faltan name y host, o device_type no es una plataforma conocida"}, 400)
    with SessionLocal() as db:
        if db.scalar(select(Device).where(Device.name == name)):
            return JSONResponse({"error": "conflict", "detail": "Ya existe un equipo con ese nombre"}, 409)
        cred = db.scalar(select(Credential).where(Credential.name == data["credential"])) if data.get("credential") else None
        grp = db.scalar(select(DeviceGroup).where(DeviceGroup.name == data["group"])) if data.get("group") else None
        proto = data.get("protocol") if data.get("protocol") in ("ssh", "telnet") else "ssh"
        d = Device(name=name[:128], host=host[:255], device_type=dtype, protocol=proto,
                   port=int(data.get("port") or (23 if proto == "telnet" else 22)), credential_id=cred.id if cred else None,
                   group_id=grp.id if grp else None, location=data.get("location"), notes=data.get("notes"),
                   enabled=bool(data.get("enabled", True)))
        db.add(d)
        db.commit()
        dev_id = d.id
    log_action(request, user, "api_device_create", name)
    return JSONResponse({"id": dev_id, "name": name}, 201)


@app.post("/api/devices/{dev_id}/backup")
def api_device_backup(request: Request, dev_id: int):
    """Respalda el equipo ahora y devuelve el resultado (first, changed, unchanged, error o disabled si está desactivado)."""
    user = require(request, "operator")
    check_device(user, dev_id)
    result = services.backup_device(dev_id, "api", user.username)
    with SessionLocal() as db:
        d = db.get(Device, dev_id)
        err = d.last_error if d else None
    log_action(request, user, "api_backup", f"equipo={dev_id}: {result}")
    return {"result": result, "error": err if result == "error" else None}


@app.get("/api/config-search")
def api_config_search(request: Request, q: str = ""):
    """Paleta Ctrl K: las primeras líneas de configuración que contienen el texto (última versión de cada equipo)."""
    user = require(request)
    q = q.strip()
    if len(q) < 2:
        return []
    ql, scope, hits = q.lower(), device_scope(user), []
    with SessionLocal() as db:
        for dev in db.scalars(select(Device).where(Device.retired_at.is_(None)).order_by(Device.name)):
            if scope is not None and dev.id not in scope:
                continue
            v = services.latest_version(db, dev.id)
            if not v:
                continue
            for n, line in enumerate(decrypt(v.content_enc).splitlines(), 1):
                if ql in line.lower():
                    hits.append({"device": dev.name, "device_id": dev.id, "line_no": n, "line": line.strip()[:120]})
                    if len(hits) >= 4:
                        return hits
    return hits


from . import routes_ops  # noqa: E402  (rutas de firmware, EOL, análisis y sistema)

app.include_router(routes_ops.router)
from . import console, security  # noqa: E402  (consola SSH web; 2 pasos, certificado, privacidad)
from . import mobile  # noqa: E402  (API para apps móviles)

app.include_router(mobile.router)
from . import mobile_app  # noqa: E402  (todas las pantallas de la app Android con servidor)

app.include_router(mobile_app.router)

app.include_router(security.router)
app.include_router(console.router)
from . import pwrotate  # noqa: E402  (cambio de contraseñas en masa)

app.include_router(pwrotate.router)
from . import assistant, consolecenter  # noqa: E402  (asistente IA; Operar › Consola)

app.include_router(assistant.router)
app.include_router(consolecenter.router)
from . import aichat  # noqa: E402  (chat del asistente en todo el sistema)

app.include_router(aichat.router)
from . import kb  # noqa: E402  (Equipo › Base de conocimiento)

app.include_router(kb.router)
from . import fxi  # noqa: E402  (imagen .fxi de WatchGuard)

app.include_router(fxi.router)
from . import mtfiles  # noqa: E402  (archivos .backup y .rsc de MikroTik)

app.include_router(mtfiles.router)
from . import credview  # noqa: E402  (ver credenciales con MFA y contraseña)

app.include_router(credview.router)
from . import retire  # noqa: E402  (equipos retirados: dañados, reemplazados o devueltos)

app.include_router(retire.router)
from . import impact, netreports  # noqa: E402  (análisis de impacto; puertos sin uso y documento de la red)

app.include_router(impact.router)
app.include_router(netreports.router)
from . import mapreport  # noqa: E402  (equipos del mapa: agregados y sin agregar)
app.include_router(mapreport.router)
from . import bulkbackup  # noqa: E402  (Respaldar todos con su progreso)
app.include_router(bulkbackup.router)
from . import favorites  # noqa: E402  (comandos favoritos de la consola)

app.include_router(favorites.router)
from . import macfind  # noqa: E402  (buscar una MAC o una IP)

app.include_router(macfind.router)
from . import nbwatch  # noqa: E402  (aviso de vecino nuevo o perdido)

app.include_router(nbwatch.router)
from . import refconfig  # noqa: E402  (configuración de referencia por modelo)

app.include_router(refconfig.router)
from . import topolayout  # noqa: E402  (distribución del mapa de la red)

app.include_router(topolayout.router)
from . import nodes as net_nodes_mod  # noqa: E402  (nodos de la red)

app.include_router(net_nodes_mod.router)
from . import zbxcorr  # noqa: E402  (correlación con Zabbix en la ficha del equipo)

app.include_router(zbxcorr.router)
from . import capacity  # noqa: E402  (Administración › Capacidad)

app.include_router(capacity.router)
from . import pro  # noqa: E402  (puertas de los módulos Pro: Licencia y módulos y sus páginas)

app.include_router(pro.router)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import FileResponse
    return FileResponse(BASE_DIR / "static" / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=604800"})


STARTED = int(time.time())  # cuándo arrancó este proceso: la página de espera sabe así que el servicio ya se reinició


@app.get("/healthz")
def healthz():
    from . import __version__
    with SessionLocal() as db:  # también verifica que la base de datos responda
        db.scalar(select(func.count(User.id)))
    return {"status": "ok", "version": __version__, "started": STARTED}


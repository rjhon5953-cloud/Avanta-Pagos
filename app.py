import base64
import os
import hmac
from decimal import Decimal
from flask import Flask, jsonify, redirect, render_template_string, request, session, g
import psycopg2
from psycopg2.extras import DictCursor
from psycopg2.pool import SimpleConnectionPool
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MONEDAS_POR_TZ = {
    "America/Guayaquil": ("$", "USD"),
    "America/Bogota": ("$", "COP"),
    "America/Lima": ("S/", "PEN"),
    "America/Mexico_City": ("$", "MXN"),
    "America/Monterrey": ("$", "MXN"),
    "America/Tijuana": ("$", "MXN"),
    "America/Santiago": ("$", "CLP"),
    "America/Argentina/Buenos_Aires": ("$", "ARS"),
    "America/La_Paz": ("Bs", "BOB"),
    "America/Asuncion": ("₲", "PYG"),
    "America/Montevideo": ("$U", "UYU"),
    "America/Caracas": ("Bs", "VES"),
    "America/Santo_Domingo": ("RD$", "DOP"),
    "America/Guatemala": ("Q", "GTQ"),
    "America/Tegucigalpa": ("L", "HNL"),
    "America/Managua": ("C$", "NIO"),
    "America/Costa_Rica": ("₡", "CRC"),
    "America/Panama": ("$", "USD"),
    "America/El_Salvador": ("$", "USD"),
    "America/Sao_Paulo": ("R$", "BRL"),
    "Europe/Madrid": ("€", "EUR"),
    "Europe/London": ("£", "GBP"),
}

def obtener_tz_activa():
    tz_name = session.get("tz") or "UTC"
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc

def ahora_local():
    return datetime.now(obtener_tz_activa())

def detectar_moneda_por_tz(tz_name):
    return MONEDAS_POR_TZ.get(tz_name, ("$", "USD"))

app = Flask(__name__)
from flask_compress import Compress # type: ignore
Compress(app)
# La clave se configura en Render; nunca se usa una clave fija dentro del código.
SECRET_KEY_DUENO = os.environ.get("SECRET_KEY_DUENO")
if not SECRET_KEY_DUENO or len(SECRET_KEY_DUENO) < 32:
    raise RuntimeError("Configura SECRET_KEY_DUENO (mínimo 32 caracteres aleatorios) en las variables de entorno.")
app.secret_key = SECRET_KEY_DUENO
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "true").lower() in ("1", "true", "yes", "on"),
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)

@app.context_processor
def inyectar_localizacion():
    return {
        "moneda": session.get("moneda_simbolo", "$"),
        "moneda_codigo": session.get("moneda_codigo", "USD"),
        "zona_horaria": session.get("tz", "UTC"),
    }

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("Error crítico: DATABASE_URL no está configurada en las variables de entorno.")

# 🔌 Pool de conexiones optimizado compartiendo tu base central de Neon
db_pool = SimpleConnectionPool(
    minconn=2,
    maxconn=15,
    dsn=DATABASE_URL,
    cursor_factory=DictCursor,
    keepalives=1,
    keepalives_idle=30,
    keepalives_interval=10,
    keepalives_count=5
)

def get_db():
    """Obtiene una conexión viva del pool descartando conexiones cerradas por Neon."""
    if 'db_conn' in g and not g.db_conn.closed:
        return g.db_conn

    for _ in range(3):
        conn = db_pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            g.db_conn = conn
            return g.db_conn
        except Exception:
            try:
                db_pool.putconn(conn, close=True)
            except Exception:
                pass

    conn = psycopg2.connect(DATABASE_URL, cursor_factory=DictCursor)
    g.db_conn = conn
    return g.db_conn

@app.teardown_appcontext
def shutdown_session(error_context=None):
    """Limpia el contexto RLS en 1 sola consulta y devuelve la conexión al pool."""
    conn = g.pop('db_conn', None)
    if conn is None:
        return
    close_conn = bool(error_context or conn.closed)
    try:
        if conn.closed:
            db_pool.putconn(conn, close=True)
            return
        conn.rollback()
        if not close_conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('avanta.tenant_id', '', false), "
                    "set_config('avanta.route_id', '', false), "
                    "set_config('avanta.migration_bypass', '', false)"
                )
            conn.commit()
        db_pool.putconn(conn, close=close_conn)
    except Exception:
        try:
            db_pool.putconn(conn, close=True)
        except Exception:
            pass

# -----------------------------------------------------------------------------
# SEGURIDAD MULTIEMPRESA: contexto de tenant, contraseñas y Row Level Security
# -----------------------------------------------------------------------------
def _password_is_hashed(value):
    value = str(value or "")
    return value.startswith(("scrypt:", "pbkdf2:sha256:"))


def _verify_password(stored_value, supplied_value):
    """Verifica hashes Werkzeug y conserva compatibilidad temporal con claves antiguas."""
    stored_value = str(stored_value or "")
    supplied_value = str(supplied_value or "")
    if not stored_value or not supplied_value:
        return False
    if _password_is_hashed(stored_value):
        try:
            return check_password_hash(stored_value, supplied_value)
        except Exception:
            return False
    return hmac.compare_digest(stored_value, supplied_value)

def _licencia_vencida(fecha_venc):
    fv = str(fecha_venc or "").strip()[:10]
    if len(fv) != 10:
        return False
    try:
        return date.fromisoformat(fv) < date.today()
    except ValueError:
        return False

def _set_tenant_context(conn, empresa_id, ruta_id=None):
    """Configura el contexto RLS en una sola consulta y lo confirma."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT set_config('avanta.tenant_id', %s, false), "
            "set_config('avanta.route_id', %s, false), "
            "set_config('avanta.migration_bypass', '', false)",
            (str(int(empresa_id)), "" if ruta_id is None else str(int(ruta_id)))
        )
    conn.commit()

def _install_tenant_rls(conn):
    """Migra columnas, repara asignaciones desde rutas y fuerza aislamiento en tablas operativas.

    Se ejecuta con bypass de migración solo en esta conexión. Las peticiones normales
    requieren tenant_id y, en Avanta Pagos, también route_id.
    """
    tablas = ("clientes", "pagos", "balance_movimientos", "configuracion")
    with conn.cursor() as cur:
        cur.execute("SELECT set_config('avanta.migration_bypass', 'on', false)")
        for tabla in tablas:
            cur.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS ruta_id INTEGER DEFAULT 1")
            cur.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS empresa_id INTEGER DEFAULT 1")

        # La ruta es la fuente de verdad de la empresa. Los pagos heredan ambos datos del cliente.
        cur.execute("""
            UPDATE clientes c
               SET empresa_id = COALESCE(r.empresa_id, 1)
              FROM rutas r
             WHERE r.id = c.ruta_id
               AND COALESCE(c.empresa_id, 1) <> COALESCE(r.empresa_id, 1)
        """)
        cur.execute("""
            UPDATE pagos p
               SET ruta_id = c.ruta_id,
                   empresa_id = COALESCE(c.empresa_id, 1)
              FROM clientes c
             WHERE c.id = p.cliente_id
               AND (p.ruta_id IS DISTINCT FROM c.ruta_id
                    OR COALESCE(p.empresa_id, 1) <> COALESCE(c.empresa_id, 1))
        """)
        for tabla in ("balance_movimientos", "configuracion"):
            cur.execute(f"""
                UPDATE {tabla} t
                   SET empresa_id = COALESCE(r.empresa_id, 1)
                  FROM rutas r
                 WHERE r.id = t.ruta_id
                   AND COALESCE(t.empresa_id, 1) <> COALESCE(r.empresa_id, 1)
            """)
        cur.execute("UPDATE clientes SET empresa_id = 1 WHERE empresa_id IS NULL")
        cur.execute("UPDATE pagos SET empresa_id = 1 WHERE empresa_id IS NULL")
        cur.execute("UPDATE balance_movimientos SET empresa_id = 1 WHERE empresa_id IS NULL")
        cur.execute("UPDATE configuracion SET empresa_id = 1 WHERE empresa_id IS NULL")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_avanta_clientes_tenant_route ON clientes(empresa_id, ruta_id, id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_avanta_pagos_tenant_route_cliente ON pagos(empresa_id, ruta_id, cliente_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_avanta_balance_tenant_route_fecha ON balance_movimientos(empresa_id, ruta_id, fecha)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_avanta_config_tenant_route_key ON configuracion(empresa_id, ruta_id, llave)")

        # Al insertar/modificar, la empresa y ruta se derivan de la ruta o cliente padre.
        cur.execute(r"""
            CREATE OR REPLACE FUNCTION avanta_set_tenant_from_parent()
            RETURNS trigger AS $$
            DECLARE v_empresa INTEGER; v_ruta INTEGER;
            BEGIN
                IF TG_TABLE_NAME = 'clientes' THEN
                    v_ruta := COALESCE(NEW.ruta_id, 1);
                    SELECT COALESCE(empresa_id, 1) INTO v_empresa FROM rutas WHERE id = v_ruta;
                ELSIF TG_TABLE_NAME = 'pagos' THEN
                    SELECT COALESCE(empresa_id, 1), ruta_id
                      INTO v_empresa, v_ruta
                      FROM clientes WHERE id = NEW.cliente_id;
                    IF v_ruta IS NOT NULL THEN NEW.ruta_id := v_ruta; END IF;
                ELSE
                    v_ruta := COALESCE(NEW.ruta_id, 1);
                    SELECT COALESCE(empresa_id, 1) INTO v_empresa FROM rutas WHERE id = v_ruta;
                END IF;
                IF v_empresa IS NULL THEN
                    RAISE EXCEPTION 'No se pudo determinar empresa/ruta para %', TG_TABLE_NAME;
                END IF;
                NEW.empresa_id := v_empresa;
                IF NEW.ruta_id IS NULL THEN NEW.ruta_id := v_ruta; END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
        """)
        for tabla in tablas:
            cur.execute(f"DROP TRIGGER IF EXISTS trg_avanta_tenant_{tabla} ON {tabla}")
            cur.execute(f"CREATE TRIGGER trg_avanta_tenant_{tabla} BEFORE INSERT OR UPDATE ON {tabla} FOR EACH ROW EXECUTE FUNCTION avanta_set_tenant_from_parent()")
            cur.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
            cur.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
            cur.execute(f"DROP POLICY IF EXISTS avanta_tenant_isolation ON {tabla}")
            cur.execute(f"""
                CREATE POLICY avanta_tenant_isolation ON {tabla}
                USING (
                    current_setting('avanta.migration_bypass', true) = 'on'
                    OR (
                        NULLIF(current_setting('avanta.tenant_id', true), '') IS NOT NULL
                        AND empresa_id = NULLIF(current_setting('avanta.tenant_id', true), '')::INTEGER
                        AND (
                            NULLIF(current_setting('avanta.route_id', true), '') IS NULL
                            OR ruta_id = NULLIF(current_setting('avanta.route_id', true), '')::INTEGER
                        )
                    )
                )
                WITH CHECK (
                    current_setting('avanta.migration_bypass', true) = 'on'
                    OR (
                        NULLIF(current_setting('avanta.tenant_id', true), '') IS NOT NULL
                        AND empresa_id = NULLIF(current_setting('avanta.tenant_id', true), '')::INTEGER
                        AND (
                            NULLIF(current_setting('avanta.route_id', true), '') IS NULL
                            OR ruta_id = NULLIF(current_setting('avanta.route_id', true), '')::INTEGER
                        )
                    )
                )
            """)
        cur.execute("SELECT set_config('avanta.migration_bypass', '', false)")
        cur.execute("SELECT set_config('avanta.tenant_id', '', false)")
        cur.execute("SELECT set_config('avanta.route_id', '', false)")


def _same_origin_request():
    """Defensa CSRF compatible con los formularios actuales: exige Origin/Referer del mismo host."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return True
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        return False
    try:
        from urllib.parse import urlsplit
        return urlsplit(source).netloc.lower() == request.host.lower()
    except Exception:
        return False


@app.after_request
def avanta_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=(self)")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

# ==========================================
# DECORADOR DE RESTRICCIÓN GERENCIAL
# ==========================================
@app.before_request
def avanta_dueno_request_context():
    if not _same_origin_request():
        return jsonify({"status": "error", "message": "Solicitud rechazada: origen no válido."}), 403
    if session.get("dueno_autenticado"):
        try:
            emp_id = int(session.get("empresa_id") or 0)
        except (TypeError, ValueError):
            emp_id = 0
        if emp_id <= 0:
            session.clear()
            return redirect("/login")
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute("SELECT id, nombre, estado, COALESCE(fecha_vencimiento, '') AS fecha_vencimiento FROM empresas WHERE id = %s", (emp_id,))
            emp = cur.fetchone()
            if not emp or str(emp["estado"] or "").lower() != "activa" or _licencia_vencida(emp["fecha_vencimiento"]):
                session.clear()
                return redirect("/login")
            ruta_id = session.get("ruta_activa_id")
            if ruta_id:
                cur.execute("SELECT id FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (int(ruta_id), emp_id))
                if not cur.fetchone():
                    session.pop("ruta_activa_id", None)
            _set_tenant_context(conn, emp_id, None)
    return None


def dueno_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("dueno_autenticado"):
            return redirect("/login")
        return f(*args, **kwargs)
    return decorated_function

def solo_dueno_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("dueno_autenticado"):
            return redirect("/login")
        if session.get("es_subusuario"):
            return redirect("/rutas")
        return f(*args, **kwargs)
    return decorated_function

def rol_permitido(*roles_validos):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not session.get("dueno_autenticado"):
                return redirect("/login")
            if not session.get("es_subusuario"):
                return f(*args, **kwargs)
            rol_actual = str(session.get("rol_usuario") or "").strip().lower()
            permitidos = [r.strip().lower() for r in roles_validos]
            if not any(p in rol_actual for p in permitidos):
                if request.path.startswith("/api/"):
                    return jsonify({"status": "error", "message": "No tienes permisos para esta acción."}), 403
                return redirect("/rutas")
            return f(*args, **kwargs)
        return decorated_function
    return decorator
# ==============================================================================
# MIGRACIÓN SEGURA MULTIRUTA EN NEON (ETAPA 1)
# ==============================================================================
def init_multiruta_db():
    import uuid
    conn = db_pool.getconn()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT set_config('avanta.migration_bypass', 'on', false)")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rutas (
                    id SERIAL PRIMARY KEY,
                    nombre VARCHAR(120) NOT NULL,
                    codigo_app VARCHAR(32) UNIQUE NOT NULL,
                    usuario_cobrador VARCHAR(80),
                    clave_cobrador TEXT,
                    estado VARCHAR(20) DEFAULT 'Activa',
                    gps_habilitado INTEGER DEFAULT 1,
                    latitud_actual VARCHAR(40),
                    longitud_actual VARCHAR(40),
                    ultima_ubicacion VARCHAR(40),
                    fecha_creacion VARCHAR(30)
                )
            """)
            for tabla in ("clientes", "pagos", "balance_movimientos", "configuracion"):
                cursor.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS ruta_id INTEGER DEFAULT 1")
                cursor.execute(f"UPDATE {tabla} SET ruta_id = 1 WHERE ruta_id IS NULL")

            cursor.execute("ALTER TABLE configuracion DROP CONSTRAINT IF EXISTS configuracion_pkey")
            cursor.execute("ALTER TABLE configuracion DROP CONSTRAINT IF EXISTS configuracion_llave_key")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS empresas (
                    id SERIAL PRIMARY KEY,
                    nombre VARCHAR(120) NOT NULL,
                    codigo VARCHAR(32) UNIQUE NOT NULL,
                    usuario_dueno VARCHAR(80) UNIQUE NOT NULL,
                    clave_dueno TEXT NOT NULL,
                    estado VARCHAR(20) DEFAULT 'Activa',
                    fecha_creacion VARCHAR(30)
                )
            """)
            for tabla in ("rutas", "clientes", "pagos", "balance_movimientos", "configuracion"):
                cursor.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS empresa_id INTEGER DEFAULT 1")
                cursor.execute(f"UPDATE {tabla} SET empresa_id = 1 WHERE empresa_id IS NULL")

            # Las contraseñas se amplían a TEXT porque los hashes Werkzeug superan 120 caracteres.
            cursor.execute("ALTER TABLE empresas ALTER COLUMN clave_dueno TYPE TEXT")
            cursor.execute("ALTER TABLE rutas ALTER COLUMN clave_cobrador TYPE TEXT")
            cursor.execute("ALTER TABLE rutas ADD COLUMN IF NOT EXISTS tope_credito NUMERIC(12,2) DEFAULT 0")
            cursor.execute("ALTER TABLE rutas ADD COLUMN IF NOT EXISTS puede_crear_creditos INTEGER DEFAULT 1")
            cursor.execute("ALTER TABLE rutas ADD COLUMN IF NOT EXISTS puede_registrar_gastos INTEGER DEFAULT 1")
            cursor.execute("ALTER TABLE rutas ADD COLUMN IF NOT EXISTS tope_gasto_diario NUMERIC(12,2) DEFAULT 0")
            cursor.execute("ALTER TABLE rutas ADD COLUMN IF NOT EXISTS clave_visible VARCHAR(120) DEFAULT ''")

            cursor.execute("SELECT COUNT(*) AS total FROM empresas")
            if int(cursor.fetchone()["total"]) == 0:
                adm_u = (os.environ.get("ADMIN_USER") or "").strip()
                adm_p = os.environ.get("ADMIN_PASS") or ""
                if not adm_u or len(adm_p) < 12:
                    raise RuntimeError("Base sin empresa inicial: configura ADMIN_USER y ADMIN_PASS (mínimo 12 caracteres) en Render.")
                f_hoy_emp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
                cursor.execute("""
                    INSERT INTO empresas (id, nombre, codigo, usuario_dueno, clave_dueno, estado, fecha_creacion)
                    VALUES (1, 'AVANTA MATRIZ', 'AVANTA01', %s, %s, 'Activa', %s)
                """, (adm_u, generate_password_hash(adm_p), f_hoy_emp))
                cursor.execute("SELECT setval(pg_get_serial_sequence('empresas', 'id'), COALESCE((SELECT MAX(id) FROM empresas), 1))")

            cursor.execute("SELECT COUNT(*) AS total FROM rutas")
            if int(cursor.fetchone()["total"]) == 0:
                u_def = (os.environ.get("COBRADOR_USER") or "").strip()
                p_def = os.environ.get("COBRADOR_PASS") or ""
                if u_def and len(p_def) >= 12:
                    cod_inicial = uuid.uuid4().hex[:10]
                    f_hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
                    cursor.execute("""
                        INSERT INTO rutas (id, nombre, codigo_app, usuario_cobrador, clave_cobrador, estado, gps_habilitado, fecha_creacion, empresa_id)
                        VALUES (1, 'RUTA - 01', %s, %s, %s, 'Activa', 1, %s, 1)
                    """, (cod_inicial, u_def, generate_password_hash(p_def), f_hoy))
                    cursor.execute("SELECT setval(pg_get_serial_sequence('rutas', 'id'), COALESCE((SELECT MAX(id) FROM rutas), 1))")

            # Migración compatible: las contraseñas antiguas en texto plano se convierten al iniciar.
            cursor.execute("SELECT id, clave_dueno FROM empresas")
            for row in cursor.fetchall():
                if row["clave_dueno"] and not _password_is_hashed(row["clave_dueno"]):
                    cursor.execute("UPDATE empresas SET clave_dueno = %s WHERE id = %s", (generate_password_hash(str(row["clave_dueno"])), row["id"]))
            cursor.execute("SELECT id, clave_cobrador FROM rutas")
            for row in cursor.fetchall():
                if row["clave_cobrador"] and not _password_is_hashed(row["clave_cobrador"]):
                    cursor.execute("UPDATE rutas SET clave_cobrador = %s WHERE id = %s", (generate_password_hash(str(row["clave_cobrador"])), row["id"]))
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS oficina_movimientos (
                    id SERIAL PRIMARY KEY,
                    empresa_id INTEGER NOT NULL DEFAULT 1,
                    tipo VARCHAR(20) NOT NULL,
                    categoria VARCHAR(60) NOT NULL,
                    concepto TEXT DEFAULT '',
                    monto NUMERIC(12,2) NOT NULL DEFAULT 0,
                    ruta_id INTEGER,
                    fecha VARCHAR(30) NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS empleados_movimientos (
                    id SERIAL PRIMARY KEY,
                    empresa_id INTEGER NOT NULL DEFAULT 1,
                    ruta_id INTEGER,
                    cobrador_nombre VARCHAR(120) NOT NULL,
                    tipo VARCHAR(30) NOT NULL,
                    concepto TEXT DEFAULT '',
                    monto NUMERIC(12,2) NOT NULL DEFAULT 0,
                    fecha VARCHAR(30) NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS subusuarios (
                    id SERIAL PRIMARY KEY,
                    empresa_id INTEGER NOT NULL DEFAULT 1,
                    nombre VARCHAR(120) NOT NULL,
                    usuario VARCHAR(80) UNIQUE NOT NULL,
                    clave TEXT NOT NULL,
                    rol VARCHAR(30) DEFAULT 'Secretaria',
                    estado VARCHAR(20) DEFAULT 'Activa',
                    fecha_creacion VARCHAR(30)
                )
            """)

            cursor.execute("CREATE INDEX IF NOT EXISTS idx_rutas_emp ON rutas(empresa_id, id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_clientes_emp_ruta ON clientes(empresa_id, ruta_id, estado)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_pagos_cliente_fecha ON pagos(cliente_id, fecha_pago_real)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_bal_emp_ruta_fecha ON balance_movimientos(empresa_id, ruta_id, fecha)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_conf_ruta_llave ON configuracion(ruta_id, llave)")
        _install_tenant_rls(conn)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"ERROR CRÍTICO init_multiruta_db; no se inicia Avanta sin migración segura: {e}")
        raise
    finally:
        try:
            conn.rollback()
            if not conn.closed:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT set_config('avanta.migration_bypass', '', false)")
                    cursor.execute("SELECT set_config('avanta.tenant_id', '', false)")
                    cursor.execute("SELECT set_config('avanta.route_id', '', false)")
                # Persistir el contexto vacío: no hacer rollback después de set_config.
                conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                db_pool.putconn(conn, close=True)
            except Exception:
                try: conn.close()
                except Exception: pass
        else:
            db_pool.putconn(conn)

init_multiruta_db()

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Acceso Gerencial</title>
    <style>
        @keyframes avantaSpin { to { transform: rotate(360deg); } }
        .avanta-spinner { width: 16px; height: 16px; border: 2.5px solid rgba(255,255,255,0.35); border-top-color: #ffffff; border-radius: 50%; display: inline-block; animation: avantaSpin 0.7s linear infinite; flex-shrink: 0; }
        * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }
        body { background: radial-gradient(circle at top, #172554 0%, #071329 58%, #040a17 100%); color: #f1f5f9; display: flex; justify-content: center; align-items: center; min-height: 100vh; padding: 18px; }
        .login-card { background: rgba(15, 23, 42, 0.9); border: 1px solid rgba(251, 191, 36, 0.22); backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px); padding: 30px 24px; border-radius: 22px; width: 100%; max-width: 375px; box-shadow: 0 24px 50px rgba(0, 0, 0, 0.55); text-align: center; }
        .logo-icon { width: 56px; height: 56px; background: linear-gradient(145deg, #0f2b5c, #1e3a8a); border: 1.5px solid rgba(251, 191, 36, 0.55); border-radius: 16px; display: flex; align-items: center; justify-content: center; margin: 0 auto 12px auto; box-shadow: 0 8px 18px rgba(0, 0, 0, 0.35); }
        .logo-title { font-size: 20px; font-weight: 900; color: #ffffff; letter-spacing: 0.4px; }
        .logo-subtitle { color: #fbbf24; font-size: 10px; margin-top: 5px; font-weight: 800; text-transform: uppercase; letter-spacing: 1.3px; display: inline-block; background: rgba(251, 191, 36, 0.12); border: 1px solid rgba(251, 191, 36, 0.28); padding: 3px 10px; border-radius: 99px; }
        .form-container { margin-top: 22px; text-align: left; }
        .input-group { margin-bottom: 15px; position: relative; }
        label { color: #cbd5e1; font-size: 10.5px; font-weight: 800; text-transform: uppercase; display: block; margin-bottom: 6px; letter-spacing: 0.5px; }
        input { width: 100%; padding: 13px 42px 13px 14px; background: rgba(2, 6, 23, 0.65); border: 1.5px solid rgba(255, 255, 255, 0.12); border-radius: 11px; color: #ffffff; font-size: 14px; font-weight: 600; outline: none; transition: all 0.2s; }
        input::placeholder { color: #64748b; font-weight: 500; }
        input:focus { border-color: #fbbf24; background: rgba(2, 6, 23, 0.9); box-shadow: 0 0 0 3px rgba(251, 191, 36, 0.14); }
        .toggle-eye { position: absolute; right: 11px; top: 30px; background: transparent; border: none; color: #94a3b8; cursor: pointer; padding: 4px; display: flex; align-items: center; }
        .btn-access { background: linear-gradient(135deg, #0f2b5c, #1d4ed8); border: 1px solid rgba(251, 191, 36, 0.45); color: #ffffff; font-weight: 800; font-size: 14px; padding: 13.5px; border-radius: 11px; width: 100%; cursor: pointer; margin-top: 6px; box-shadow: 0 6px 16px rgba(15, 43, 92, 0.45); display: flex; align-items: center; justify-content: center; transition: all 0.2s; }
        .btn-access:hover { filter: brightness(1.08); }
        .btn-access:active { transform: scale(0.99); }
        .error-msg { background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.45); color: #fca5a5; padding: 10px 12px; border-radius: 10px; font-size: 12px; font-weight: 700; margin-bottom: 14px; text-align: left; }
    </style>
</head>
<body>
    <div class="login-card">
        <div class="logo-icon">
            <svg width="28" height="28" viewBox="0 0 32 32" fill="none">
                <path d="M16 4L6 27H11.5L13.5 22H18.5L20.5 27H26L16 4ZM14.8 18L16 14.5L17.2 18H14.8Z" fill="#ffffff"/>
                <path d="M5 19L26 9M26 9H19M26 9V16" stroke="#fbbf24" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
        </div>
        <div class="logo-title">AVANTA MASTER</div>
        <div class="logo-subtitle">Consola Administrativa</div>
        <div class="form-container">
            {% if error %}
                <div class="error-msg">{{ error }}</div>
            {% endif %}
            <form action="/login" method="POST" onsubmit="setTimeout(() => { const b = document.getElementById('btnDueñoSubmit'); if(b){ b.disabled = true; b.innerHTML = '<span class=&quot;avanta-spinner&quot; style=&quot;vertical-align:middle; margin-right:7px;&quot;></span>Autenticando...'; } }, 10);">
                <div class="input-group">
                    <label>Usuario Máster</label>
                    <input type="text" name="usuario" required placeholder="Ingresa tu usuario corporativo">
                </div>
                <div class="input-group">
                    <label>Contraseña Gerencial</label>
                    <input type="password" id="inputClaveDueno" name="clave" required placeholder="••••••••">
                    <button type="button" class="toggle-eye" onclick="const i=document.getElementById('inputClaveDueno'); i.type = i.type==='password'?'text':'password';" title="Ver contraseña">
                        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="#94a3b8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                            <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>
                            <circle cx="12" cy="12" r="3"/>
                        </svg>
                    </button>
                </div>
                <button type="submit" id="btnDueñoSubmit" class="btn-access">Autenticar Identidad</button>
                <input type="hidden" name="tz_cliente" id="tz_cliente" value="UTC">
                <script>
                    try {
                        document.getElementById('tz_cliente').value = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
                    } catch (e) {}
                </script>
            </form>
        </div>
    </div>
</body>
</html>
"""
# ==========================================
# INTERFAZ DEL DASHBOARD MINIMALISTA PREMIUM
# ==========================================
HTML_DASHBOARD = """
<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Consola Gerencial</title>
    <style>
        * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 0; }
        body { background: #f1f5f9; color: #0f172a; padding: 14px 14px 36px 14px; min-height: 100vh; }
        .container { max-width: 620px; margin: 0 auto; }

        /* Cabecera Ejecutiva Bancaria */
        .exec-header {
            background: linear-gradient(135deg, #0b1f44 0%, #0f2b5c 60%, #1e3a8a 100%);
            color: #ffffff;
            padding: 18px;
            border-radius: 18px;
            margin-bottom: 14px;
            box-shadow: 0 10px 24px rgba(15, 43, 92, 0.22);
        }
        .brand-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
        .brand-left { display: flex; align-items: center; gap: 11px; }
        .logo-box {
            width: 42px; height: 42px; border-radius: 12px;
            background: rgba(255,255,255,0.12); border: 1px solid rgba(56,189,248,0.35);
            display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .brand-title { font-size: 17px; font-weight: 900; letter-spacing: 0.4px; }
        .brand-sub { font-size: 11px; color: #bae6fd; font-weight: 600; margin-top: 2px; }
        .status-pill {
            padding: 5px 10px; border-radius: 999px; font-size: 10.5px; font-weight: 800;
            display: inline-flex; align-items: center; gap: 5px; white-space: nowrap;
        }
        .pill-open { background: rgba(34,197,94,0.2); color: #86efac; border: 1px solid rgba(134,239,172,0.4); }
        .pill-closed { background: rgba(248,113,113,0.2); color: #fca5a5; border: 1px solid rgba(252,165,165,0.4); }

        .nav-actions { display: flex; gap: 8px; margin-top: 15px; }
        .btn-base {
            flex: 1; padding: 11px 12px; border-radius: 11px; font-weight: 800; font-size: 12.5px;
            cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px;
            text-decoration: none; border: none; transition: transform 0.15s;
        }
        .btn-base:active { transform: scale(0.98); }
        .btn-open-box { background: #38bdf8; color: #0b1f44; box-shadow: 0 4px 12px rgba(56,189,248,0.3); }
        .btn-logout { background: rgba(255,255,255,0.12); color: #ffffff; border: 1px solid rgba(255,255,255,0.22); flex: 0.55; }

        /* Tarjetas KPI Financieras */
        .kpi-hero {
            background: #ffffff; border-radius: 16px; padding: 16px; margin-bottom: 10px;
            border: 1px solid #e2e8f0; box-shadow: 0 3px 10px rgba(15,23,42,0.04);
            display: flex; align-items: center; justify-content: space-between;
        }
        .kpi-grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 14px; }
        .kpi-mini {
            background: #ffffff; border-radius: 15px; padding: 14px;
            border: 1px solid #e2e8f0; box-shadow: 0 3px 10px rgba(15,23,42,0.03);
        }
        .dueno-tabs { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; background: #e2e8f0; padding: 5px; border-radius: 14px; margin-bottom: 14px; }
        .dueno-tab-btn { border: none; background: transparent; color: #475569; font-weight: 800; font-size: 12px; padding: 9px 4px; border-radius: 10px; cursor: pointer; transition: all 0.15s; }
        .dueno-tab-btn.active { background: #0f2b5c; color: #ffffff; box-shadow: 0 2px 6px rgba(15,43,92,0.22); }
        .dueno-tab-panel { display: none; }
        .dueno-tab-panel.active { display: block; }
        .kpi-lbl { font-size: 11px; font-weight: 700; color: #64748b; text-transform: uppercase; letter-spacing: 0.3px; }
        .kpi-num-lg { font-size: 24px; font-weight: 900; color: #0f2b5c; margin-top: 4px; }
        .kpi-num-md { font-size: 18px; font-weight: 900; color: #0f172a; margin-top: 5px; }
        .kpi-badge-ic {
            width: 42px; height: 42px; border-radius: 12px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }

        /* Sección Auditoría de Carteras */
        .section-card {
            background: #ffffff; padding: 16px; border-radius: 16px;
            border: 1px solid #e2e8f0; box-shadow: 0 3px 10px rgba(15,23,42,0.04);
        }
        .section-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
        .section-head h3 { font-size: 14.5px; font-weight: 900; color: #0f172a; }
        .count-pill { background: #eff6ff; color: #1d4ed8; font-size: 11px; font-weight: 800; padding: 3px 9px; border-radius: 999px; }

        .search-box {
            width: 100%; padding: 10px 12px; border-radius: 10px; border: 1.5px solid #cbd5e1;
            font-size: 13px; color: #0f172a; margin-bottom: 10px; outline: none; background: #f8fafc;
        }
        .search-box:focus { border-color: #0f2b5c; background: #ffffff; }

        .filter-bar { display: flex; gap: 6px; margin-bottom: 14px; overflow-x: auto; padding-bottom: 2px; }
        .btn-filter {
            flex: 1; text-align: center; padding: 8px 10px; border-radius: 9px; font-size: 11.5px; font-weight: 700;
            text-decoration: none; background: #f8fafc; color: #475569; border: 1px solid #e2e8f0; white-space: nowrap;
        }
        .btn-filter.active { background: #0f2b5c; color: #ffffff; border-color: #0f2b5c; }

        .client-card {
            border: 1px solid #e2e8f0; border-radius: 13px; padding: 13px; margin-bottom: 10px;
            background: #ffffff; transition: border-color 0.2s;
        }
        .client-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
        .client-name { font-size: 14px; font-weight: 800; color: #0f172a; }
        .client-sub { font-size: 11.5px; color: #64748b; margin-top: 2px; font-weight: 600; }

        .badge-status { padding: 3px 8px; border-radius: 7px; font-size: 10px; font-weight: 800; text-transform: uppercase; }
        .status-activo { background: #dcfce7; color: #15803d; }
        .status-bloqueado { background: #fee2e2; color: #b91c1c; }
        .status-inactivo { background: #f1f5f9; color: #475569; }

        .progress-track { width: 100%; height: 6px; background: #e2e8f0; border-radius: 99px; overflow: hidden; margin: 10px 0; }
        .progress-fill { height: 100%; background: linear-gradient(90deg, #0f2b5c, #2563eb); border-radius: 99px; }

        .client-financials {
            display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;
            background: #f8fafc; padding: 8px 10px; border-radius: 9px; font-size: 11.5px; text-align: center;
        }
        .fin-lbl { font-size: 10px; color: #64748b; display: block; }
        .fin-val { font-weight: 800; font-size: 12.5px; margin-top: 1px; display: block; }

        .client-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 10px; }
        .btn-adm {
            padding: 7px 12px; border-radius: 8px; font-size: 11px; font-weight: 800;
            border: none; cursor: pointer; display: inline-flex; align-items: center; gap: 5px;
        }
        .btn-toggle-status { background: #e2e8f0; color: #334155; }
        .btn-delete-cust { background: #fee2e2; color: #b91c1c; }
        /* === MODO ESCRITORIO (PC / Pantallas anchas) === */
        @media (min-width: 960px) {
            body { padding: 24px 36px 50px 36px; }
            .container { max-width: 1360px; }
            .exec-header { padding: 22px 28px; border-radius: 20px; }
            .brand-title { font-size: 20px; }
            .brand-sub { font-size: 12.5px; }
            .nav-actions { max-width: 520px; }
            .kpi-hero { padding: 20px 24px; }
            .kpi-grid-2 { gap: 14px; }
            .kpi-mini { padding: 18px 20px; }
            .kpi-num-lg { font-size: 28px; }
            .kpi-num-md { font-size: 21px; }
            .dueno-tabs { gap: 8px; padding: 6px; }
            .dueno-tab-btn { font-size: 13.5px; padding: 11px 8px; }
            .section-card { padding: 22px 26px; }
            .client-card { padding: 16px 20px; transition: transform 0.15s ease, box-shadow 0.15s ease; }
            .client-card:hover { transform: translateY(-2px); box-shadow: 0 6px 16px rgba(15, 43, 92, 0.07); }
            .client-name { font-size: 15.5px; }
            .client-financials { padding: 10px 14px; font-size: 12.5px; }
            .fin-val { font-size: 14px; }
        }
    </style>
</head>
<body>
    <div class="container">
        <!-- CABECERA EJECUTIVA AVANTA PAGOS -->
        <div class="exec-header">
            <div class="brand-row">
                <div class="brand-left">
                    <div class="logo-box">
                        <svg width="24" height="24" viewBox="0 0 32 32" fill="none">
                            <path d="M16 4L6 27H11.5L13.5 22H18.5L20.5 27H26L16 4ZM14.8 18L16 14.5L17.2 18H14.8Z" fill="#ffffff"/>
                            <path d="M5 19L26 9M26 9H19M26 9V16" stroke="#38bdf8" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
                        </svg>
                    </div>
                    <div>
                        <div class="brand-title">AVANTA MASTER</div>
                        <div class="brand-sub">Consola Gerencial • {{ nombre_ruta }}</div>
                    </div>
                </div>
                {% if caja_abierta %}
                <span class="status-pill pill-open">● Jornada Activa</span>
                {% else %}
                <span class="status-pill pill-closed">● Caja Cerrada</span>
                {% endif %}
            </div>

            <div class="nav-actions">
                {% if caja_abierta %}
                <form action="/admin/cerrar-caja" method="POST" style="flex:1.2; display:flex;" onsubmit="return confirmarFormDueno(event, 'Cerrar Caja', '¿Cerrar y bloquear la caja de esta ruta ahora mismo?');">
                    <button type="submit" class="btn-base" style="background:#ef4444; color:#ffffff; box-shadow:0 4px 12px rgba(239,68,68,0.3);">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
                        Cerrar Caja
                    </button>
                </form>
                {% else %}
                <form action="/admin/dar-pase" method="POST" style="flex:1.2; display:flex;">
                    <button type="submit" class="btn-base btn-open-box">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 9.9-1"></path></svg>
                        Abrir Jornada
                    </button>
                </form>
                {% endif %}
                <a href="/rutas" class="btn-base" style="background:rgba(255,255,255,0.18); color:#ffffff; border:1px solid rgba(255,255,255,0.28); text-decoration:none;">
                    Rutas
                </a>
                <a href="/seguridad" class="btn-base" style="background:rgba(239,68,68,0.25); color:#fecaca; border:1px solid rgba(248,113,113,0.45); text-decoration:none;">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path></svg>
                    Alertas
                </a>
                <a href="/logout" class="btn-base btn-logout">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"></path><polyline points="16 17 21 12 16 7"></polyline><line x1="21" y1="12" x2="9" y2="12"></line></svg>
                    Salir
                </a>
            </div>
        </div>

        <div class="dueno-tabs">
            <button type="button" class="dueno-tab-btn active" id="btn-tab-resumen" onclick="cambiarTabDueno('resumen')">Resumen</button>
            <button type="button" class="dueno-tab-btn" id="btn-tab-caja" onclick="cambiarTabDueno('caja')">Caja</button>
            <button type="button" class="dueno-tab-btn" id="btn-tab-cartera" onclick="cambiarTabDueno('cartera')">Cartera</button>
            <button type="button" class="dueno-tab-btn" id="btn-tab-sistema" onclick="cambiarTabDueno('sistema')">Sistema</button>
        </div>

        <div id="tab-resumen" class="dueno-tab-panel active">
            <!-- KPI PRINCIPAL: CAPITAL ACTIVO EN CALLE -->
            <div class="kpi-hero">
                <div>
                    <div class="kpi-lbl">Capital Neto Activo en Calle</div>
                    <div class="kpi-num-lg">{{ moneda }}{{ "{:,.2f}".format(capital_en_calle) }}</div>
                    <div style="font-size:11px; color:#64748b; margin-top:2px; font-weight:600;">Saldo pendiente total por recuperar en ruta</div>
                </div>
                <div class="kpi-badge-ic" style="background:#eff6ff; color:#1d4ed8;">
                    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><line x1="2" y1="10" x2="22" y2="10"/></svg>
                </div>
            </div>

            <!-- KPI SECUNDARIOS -->
            <div class="kpi-grid-2">
                <div class="kpi-mini">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <span class="kpi-lbl">Recaudo Hoy</span>
                        <span style="width:26px; height:26px; border-radius:8px; background:#dcfce7; color:#16a34a; display:flex; align-items:center; justify-content:center;">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/></svg>
                        </span>
                    </div>
                    <div class="kpi-num-md" style="color:#16a34a;">{{ moneda }}{{ "{:,.2f}".format(recaudo_hoy) }}</div>
                    <div style="font-size:10.5px; color:#64748b; margin-top:2px;">Cobrado en efectivo</div>
                </div>

                <div class="kpi-mini">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <span class="kpi-lbl">Microseguros</span>
                        <span style="width:26px; height:26px; border-radius:8px; background:#f3e8ff; color:#7e22ce; display:flex; align-items:center; justify-content:center;">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
                        </span>
                    </div>
                    <div class="kpi-num-md" style="color:#6b21a8;">{{ moneda }}{{ "{:,.2f}".format(total_seguros) }}</div>
                    <div style="font-size:10.5px; color:#64748b; margin-top:2px;">Fondo acumulado</div>
                </div>
            </div>

            <!-- EFECTIVIDAD DE COBRO DEL DÍA -->
            <div class="section-card" style="border-left:4px solid #0284c7;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                    <div>
                        <div class="kpi-lbl">Efectividad de Cobro Hoy</div>
                        <div style="font-size:11.5px; color:#475569; font-weight:700; margin-top:2px;">
                            {{ moneda }}{{ "{:,.2f}".format(recaudo_hoy) }} de {{ moneda }}{{ "{:,.2f}".format(esperado_hoy) }} esperados
                        </div>
                    </div>
                    <span style="font-size:18px; font-weight:900; color:{{ '#16a34a' if efectividad_hoy >= 75 else ('#d97706' if efectividad_hoy >= 40 else '#dc2626') }};">
                        {{ efectividad_hoy }}%
                    </span>
                </div>
                <div style="width:100%; height:9px; background:#e2e8f0; border-radius:99px; overflow:hidden;">
                    <div style="width:{{ efectividad_hoy }}%; height:100%; background:{{ 'linear-gradient(90deg, #16a34a, #22c55e)' if efectividad_hoy >= 75 else ('linear-gradient(90deg, #d97706, #f59e0b)' if efectividad_hoy >= 40 else 'linear-gradient(90deg, #dc2626, #ef4444)') }}; border-radius:99px; transition:width 0.3s;"></div>
                </div>
            </div>
        </div>
        <div id="tab-caja" class="dueno-tab-panel">

        <!-- MÓDULO 1: BALANCE MAESTRO Y AUDITORÍA DE GASTOS -->
        <div class="section-card" style="margin-bottom:14px; border-left:4px solid #0f2b5c;">
            <div class="section-head" style="margin-bottom:10px; align-items:flex-start;">
                <div>
                    <div class="kpi-lbl">Balance Maestro • Efectivo Neto</div>
                    <div style="font-size:23px; font-weight:900; color:#0f2b5c; margin-top:2px;">${{ "%.2f"|format(balance_maestro) }}</div>
                </div>
                <div style="text-align:right; display:flex; flex-direction:column; gap:4px;">
                    <div>
                        <div class="kpi-lbl">Transferencias Hoy</div>
                        <div style="font-size:14px; font-weight:900; color:#0284c7;">+${{ "%.2f"|format(total_transferencias_hoy) }}</div>
                    </div>
                    <div>
                        <div class="kpi-lbl">Gastos Hoy</div>
                        <div style="font-size:14px; font-weight:900; color:#dc2626;">-${{ "%.2f"|format(gastos_hoy) }}</div>
                    </div>
                </div>
            </div>

            <div style="display:flex; gap:8px; margin-bottom:14px;">
                <button type="button" onclick="abrirModalCapital('INYECCION')"
                        style="flex:1; padding:10px; background:#0f2b5c; color:#ffffff; border:none; border-radius:10px; font-weight:800; font-size:12px; cursor:pointer;">
                    + Inyectar Capital
                </button>
                <button type="button" onclick="abrirModalCapital('RETIRO')"
                        style="flex:1; padding:10px; background:#f1f5f9; color:#0f172a; border:1px solid #cbd5e1; border-radius:10px; font-weight:800; font-size:12px; cursor:pointer;">
                    - Retirar Capital
                </button>
            </div>

            <div style="font-size:11px; font-weight:800; color:#475569; text-transform:uppercase; margin-bottom:8px; letter-spacing:0.3px;">
                Auditoría de Gastos y Movimientos ({{ movimientos_hoy|length }})
            </div>
            <div style="max-height:190px; overflow-y:auto; display:flex; flex-direction:column; gap:6px;">
                {% for m in movimientos_hoy %}
                {% set es_egreso = (m['tipo'] or '')|lower in ['egreso', 'gasto', 'retiro', 'salida'] %}
                <div style="display:flex; justify-content:space-between; align-items:center; background:#f8fafc; padding:8px 10px; border-radius:9px; border:1px solid #e2e8f0; font-size:12px;">
                    <div style="padding-right:8px;">
                        <div style="font-weight:800; color:#0f172a;">{{ m['concepto'] or 'Movimiento sin detalle' }}</div>
                        <div style="font-size:10.5px; color:#64748b;">{{ m['categoria'] or 'Operativo' }} • {{ m['fecha'] }}</div>
                    </div>
                    <div style="display:flex; align-items:center; gap:8px; flex-shrink:0;">
                        <div style="font-weight:900; white-space:nowrap; color:{{ '#dc2626' if es_egreso else '#16a34a' }};">
                            {{ '-' if es_egreso else '+' }}{{ moneda }}{{ "{:,.2f}".format((m['monto'] or 0)|float) }}
                        </div>
                        {% if es_egreso and m.get('id') %}
                        <form action="/admin/anular-movimiento/{{ m['id'] }}" method="POST" style="margin:0;" onsubmit="return confirmarFormDueno(event, 'Anular Egreso', '¿Anular este egreso y devolver el monto al balance?');">
                            <button type="submit" style="background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:6px; padding:3px 7px; font-size:10px; font-weight:800; cursor:pointer;">
                                Anular
                            </button>
                        </form>
                        {% endif %}
                    </div>
                </div>
                {% else %}
                <div style="text-align:center; color:#94a3b8; font-size:11.5px; padding:10px;">Sin gastos ni movimientos registrados hoy.</div>
                {% endfor %}
            </div>
            <div style="margin-top:14px; padding-top:12px; border-top:1px dashed #cbd5e1;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <div style="font-size:11px; font-weight:800; color:#0369a1; text-transform:uppercase; letter-spacing:0.3px;">
                    Detalle de Transferencias Hoy ({{ transferencias_hoy|length }})
                </div>
                <span style="background:#e0f2fe; color:#0369a1; padding:2px 8px; border-radius:99px; font-size:11px; font-weight:900;">
                    +${{ "%.2f"|format(total_transferencias_hoy) }}
                </span>
            </div>
            <div style="max-height:170px; overflow-y:auto; display:flex; flex-direction:column; gap:6px;">
                {% for tr in transferencias_hoy %}
                <div style="display:flex; justify-content:space-between; align-items:center; background:#f0f9ff; padding:8px 10px; border-radius:9px; border:1px solid #bae6fd; font-size:12px;">
                    <div style="padding-right:8px;">
                        <div style="font-weight:800; color:#0c4a6e;">{{ tr['nombre'] }} <span style="font-size:10.5px; color:#64748b; font-weight:600;">(ID:{{ tr['cliente_id'] }})</span></div>
                        <div style="font-size:10.5px; color:#0369a1;">{{ tr['metodo_pago'] }} • {{ tr['fecha_hora'] }}{% if tr['telefono'] %} • {{ tr['telefono'] }}{% endif %}</div>
                    </div>
                    <div style="font-weight:900; color:#0284c7; white-space:nowrap;">
                        +{{ moneda }}{{ "{:,.2f}".format((tr['monto'] or 0)|float) }}
                    </div>
                </div>
                {% else %}
                <div style="text-align:center; color:#94a3b8; font-size:11.5px; padding:8px;">Sin transferencias registradas hoy.</div>
                {% endfor %}
            </div>
        </div>
        </div>

        <div style="background:#ffffff; border-radius:18px; padding:16px; border:1px solid #e2e8f0; box-shadow:0 4px 14px rgba(15,23,42,0.04); margin:0 0 14px 0;">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:10px;">
                <div>
                    <div style="font-size:11.5px; font-weight:900; color:#0f2b5c; text-transform:uppercase; letter-spacing:0.4px;">
                        Auditoría GPS de Visitas
                    </div>
                    <div style="font-size:11px; color:#64748b;">Ubicación exacta al cobrar o marcar No Pago</div>
                </div>
                <div style="display:flex; align-items:center; gap:6px;">
                    <input type="date" id="filtroFechaGps" onchange="cargarAuditoriaGps()"
                        style="padding:6px 8px; border:1.5px solid #cbd5e1; border-radius:8px; font-size:11.5px; font-weight:700; color:#0f172a;">
                    <button type="button" onclick="cargarAuditoriaGps()"
                            style="background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; border-radius:8px; padding:6px 10px; font-size:11.5px; font-weight:800; cursor:pointer;">
                        Actualizar
                    </button>
                </div>
            </div>
            <div id="listaAuditoriaGps" style="display:flex; flex-direction:column; gap:8px; max-height:340px; overflow-y:auto;">
                <div style="text-align:center; padding:14px; font-size:12px; color:#94a3b8;">Cargando registros GPS...</div>
            </div>
        </div>

        <!-- MÓDULO 2: UTILIDADES Y HISTORIAL DE CIERRES DE CAJA -->
        <div class="section-card" style="margin-bottom:14px; border-left:4px solid #16a34a;">
            <div class="section-head" style="margin-bottom:10px;">
                <h3>Rentabilidad y Utilidades</h3>
                <span class="count-pill" style="background:#dcfce7; color:#15803d;">Cartera Activa</span>
            </div>

            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:12px;">
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Interés Proyectado</div>
                    <div style="font-size:17px; font-weight:900; color:#16a34a; margin-top:2px;">+${{ "%.2f"|format(utilidad_bruta) }}</div>
                    <div style="font-size:10px; color:#64748b;">Sobre ${{ "%.2f"|format(capital_prestado) }} prestados</div>
                </div>
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Utilidad Neta Est.</div>
                    <div style="font-size:17px; font-weight:900; color:{{ '#0f2b5c' if utilidad_neta >= 0 else '#dc2626' }}; margin-top:2px;">
                        ${{ "%.2f"|format(utilidad_neta) }}
                    </div>
                    <div style="font-size:10px; color:#64748b;">Interés menos gastos</div>
                </div>
            </div>

            <div style="font-size:11px; font-weight:800; color:#475569; text-transform:uppercase; margin-bottom:8px; letter-spacing:0.3px;">
                Historial de Cierres de Caja ({{ historial_cierres|length }})
            </div>
            <div style="max-height:185px; overflow-y:auto; display:flex; flex-direction:column; gap:6px;">
                {% for ci in historial_cierres %}
                <div style="background:#f8fafc; padding:9px 10px; border-radius:9px; border:1px solid #e2e8f0; font-size:11.5px;">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                        <span style="font-weight:900; color:#0f172a;">{{ ci['fecha'] }}</span>
                        {% if ci['diferencia'] == 0 %}
                        <span style="background:#dcfce7; color:#15803d; font-weight:800; font-size:10px; padding:2px 7px; border-radius:6px;">CUADRADO</span>
                        {% elif ci['diferencia'] < 0 %}
                        <span style="background:#fee2e2; color:#b91c1c; font-weight:800; font-size:10px; padding:2px 7px; border-radius:6px;">FALTANTE ${{ "%.2f"|format(ci['diferencia']|abs) }}</span>
                        {% else %}
                        <span style="background:#dbeafe; color:#1d4ed8; font-weight:800; font-size:10px; padding:2px 7px; border-radius:6px;">SOBRANTE +${{ "%.2f"|format(ci['diferencia']) }}</span>
                        {% endif %}
                    </div>
                    <div style="display:flex; justify-content:space-between; color:#475569; font-size:11px;">
                        <span>Sistema: <b>${{ "%.2f"|format(ci['esperado']) }}</b></span>
                        <span>Entregado: <b>${{ "%.2f"|format(ci['entregado']) }}</b></span>
                    </div>
                </div>
                {% else %}
                <div style="text-align:center; color:#94a3b8; font-size:11.5px; padding:10px;">Aún no se han registrado cierres de caja.</div>
                {% endfor %}
            </div>
        </div>
        
        <!-- MÓDULO 3: REPORTE HISTÓRICO POR RANGO DE FECHAS -->
        <div class="section-card" style="margin-bottom:14px; border-left:4px solid #7c3aed;">
            <div class="section-head" style="margin-bottom:10px;">
                <h3>Reporte por Rango de Fechas</h3>
                <span class="count-pill" style="background:#f3e8ff; color:#6b21a8;">Histórico</span>
            </div>

            <div style="display:flex; gap:6px; margin-bottom:10px;">
                <button type="button" onclick="setRangoRapido(0)" style="flex:1; padding:7px; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:8px; font-size:11px; font-weight:800; color:#334155; cursor:pointer;">Hoy</button>
                <button type="button" onclick="setRangoRapido(7)" style="flex:1; padding:7px; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:8px; font-size:11px; font-weight:800; color:#334155; cursor:pointer;">Últimos 7 días</button>
                <button type="button" onclick="setRangoRapido(30)" style="flex:1; padding:7px; background:#f1f5f9; border:1px solid #cbd5e1; border-radius:8px; font-size:11px; font-weight:800; color:#334155; cursor:pointer;">30 días</button>
            </div>

            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:10px;">
                <div>
                    <label style="font-size:10px; font-weight:800; color:#64748b; display:block; margin-bottom:3px;">DESDE</label>
                    <input type="date" id="repDesde" style="width:100%; padding:8px; border:1.5px solid #cbd5e1; border-radius:9px; font-size:12px; font-weight:700; color:#0f172a;">
                </div>
                <div>
                    <label style="font-size:10px; font-weight:800; color:#64748b; display:block; margin-bottom:3px;">HASTA</label>
                    <input type="date" id="repHasta" style="width:100%; padding:8px; border:1.5px solid #cbd5e1; border-radius:9px; font-size:12px; font-weight:700; color:#0f172a;">
                </div>
            </div>

            <button type="button" id="btnConsultarRango" onclick="consultarReporteRango()"
                    style="width:100%; padding:10px; background:#0f2b5c; color:#ffffff; border:none; border-radius:10px; font-weight:800; font-size:12.5px; cursor:pointer; margin-bottom:12px;">
                Consultar Periodo
            </button>

            <div id="resReporteRango" style="display:none; grid-template-columns:1fr 1fr; gap:8px;">
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Total Recaudado</div>
                    <div id="repValRecaudado" style="font-size:16px; font-weight:900; color:#16a34a; margin-top:2px;">{{ moneda }}0.00</div>
                </div>
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Total Colocado</div>
                    <div id="repValColocado" style="font-size:16px; font-weight:900; color:#0f2b5c; margin-top:2px;">{{ moneda }}0.00</div>
                </div>
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Gastos Operativos</div>
                    <div id="repValGastos" style="font-size:16px; font-weight:900; color:#dc2626; margin-top:2px;">{{ moneda }}0.00</div>
                </div>
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Flujo Neto</div>
                    <div id="repValNeto" style="font-size:16px; font-weight:900; color:#0284c7; margin-top:2px;">{{ moneda }}0.00</div>
                </div>
                <div style="background:#f8fafc; padding:10px; border-radius:10px; border:1px solid #e2e8f0;">
                    <div class="kpi-lbl">Capital Recuperado</div>
                    <div id="repValCapRec" style="font-size:15px; font-weight:900; color:#475569; margin-top:2px;">{{ moneda }}0.00</div>
                    <div style="font-size:10px; color:#64748b;">Reinvertir en ruta</div>
                </div>
                <div style="background:#f0fdf4; padding:10px; border-radius:10px; border:1px solid #bbf7d0;">
                    <div class="kpi-lbl" style="color:#15803d;">Interés Real Ganado</div>
                    <div id="repValIntGan" style="font-size:15px; font-weight:900; color:#16a34a; margin-top:2px;">{{ moneda }}0.00</div>
                    <div style="font-size:10px; color:#15803d;">Ganancia bruta del periodo</div>
                </div>
                <div style="grid-column:1 / -1; background:#ecfdf5; padding:12px; border-radius:11px; border:1.5px solid #34d399;">
                    <div style="display:flex; justify-content:space-between; align-items:center;">
                        <div>
                            <div class="kpi-lbl" style="color:#047857;">Ganancia Neta Retirable</div>
                            <div style="font-size:10.5px; color:#065f46;">Libre para retirar sin tocar tu capital</div>
                        </div>
                        <div id="repValGanRet" style="font-size:20px; font-weight:900; color:#059669;">{{ moneda }}0.00</div>
                    </div>
                    <div style="display:flex; gap:6px; margin-top:9px;">
                        <button type="button" onclick="abrirModalCapital('RETIRO_GANANCIA')"
                                style="flex:1; padding:8px; background:#059669; color:#ffffff; border:none; border-radius:8px; font-size:11.5px; font-weight:800; cursor:pointer;">
                            Retirar Ganancia
                        </button>
                        <button type="button" onclick="abrirModalCapital('RETIRO_SEGURO')"
                                style="flex:1; padding:8px; background:#7c3aed; color:#ffffff; border:none; border-radius:8px; font-size:11.5px; font-weight:800; cursor:pointer;">
                            Retirar Microseguro (<span id="repValFondoMs">{{ moneda }}0.00</span>)
                        </button>
                    </div>
                </div>
            </div>
        </div>
        
        </div>
        <div id="tab-cartera" class="dueno-tab-panel">

        <div class="section-card">
            <div class="section-head">
                <h3>Auditoría Real de Carteras</h3>
                <span class="count-pill" id="contadorClientesDueno">{{ clientes|length }} registros</span>
            </div>

            <input type="text" id="buscadorDueno" class="search-box" oninput="filtrarClientesDueno()" placeholder="Buscar cliente por nombre...">

            <div class="filter-bar">
                <button type="button" class="btn-filter active" onclick="cambiarFiltroEstadoDueno('Todos', this)">Todos</button>
                <button type="button" class="btn-filter" onclick="cambiarFiltroEstadoDueno('Activo', this)">Activos</button>
                <button type="button" class="btn-filter" onclick="cambiarFiltroEstadoDueno('Bloqueado', this)">Bloqueados</button>
                <button type="button" class="btn-filter" onclick="cambiarFiltroEstadoDueno('Inactivo', this)">Liquidados</button>
            </div>

            <div style="margin-bottom:12px; background:#fffbeb; border:1px solid #fde68a; border-radius:12px; overflow:hidden;">
                <button type="button" onclick="toggleNoRecaudados()" style="width:100%; padding:10px 12px; background:transparent; border:none; display:flex; justify-content:space-between; align-items:center; cursor:pointer; color:#92400e; font-weight:900; font-size:12px;">
                    <span>Pendientes de Cobro Hoy ({{ clientes_pendientes_hoy|length }})</span>
                    <span id="iconoNoRecaudados">▼</span>
                </button>
                <div id="panelNoRecaudados" style="display:none; max-height:210px; overflow-y:auto; background:#ffffff; border-top:1px solid #fde68a;">
                    {% for p in clientes_pendientes_hoy %}
                    <div style="display:flex; justify-content:space-between; align-items:center; padding:8px 12px; border-bottom:1px solid #f1f5f9; font-size:11.5px;">
                        <div>
                            <div style="font-weight:800; color:#0f172a;">{{ p['nombre'] }}</div>
                            <div style="font-size:10.5px; color:#64748b;">{{ p['frecuencia'] or 'Diaria' }} • Tel: {{ p['telefono'] or 'N/A' }}</div>
                        </div>
                        <div style="text-align:right;">
                            <div style="font-weight:900; color:#b45309;">Cuota {{ moneda }}{{ "%.2f"|format((p['valor_cuota'] or 0)|float) }}</div>
                            <div style="font-size:10px; color:#64748b;">Saldo: {{ moneda }}{{ "%.2f"|format((p['saldo_real'] or 0)|float) }}</div>
                        </div>
                    </div>
                    {% else %}
                    <div style="padding:12px; text-align:center; color:#15803d; font-size:11.5px; font-weight:700;">Todos los clientes programados hoy ya están cobrados.</div>
                    {% endfor %}
                </div>
            </div>

            <!-- AGRUPACIÓN Y RENDIMIENTO POR CAPITAL -->
            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:12px; padding:10px 12px; margin-bottom:12px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                    <span style="font-size:11px; font-weight:800; color:#0f2b5c; text-transform:uppercase;">Rendimiento por Capital</span>
                    <span id="capResumenTag" style="font-size:11px; font-weight:800; color:#1d4ed8; background:#dbeafe; padding:2px 8px; border-radius:99px;">Todos</span>
                </div>

                <div style="display:flex; gap:6px; margin-bottom:8px;">
                    <select id="selectCapitalDueno" onchange="seleccionarCapitalDropdown(this.value)"
                            style="flex:1; padding:7px 9px; border-radius:8px; border:1px solid #cbd5e1; background:#ffffff; color:#0f172a; font-size:12px; font-weight:700;">
                        <option value="TODOS">Todos los capitales</option>
                        <option value="50">$50</option>
                        <option value="100">$100</option>
                        <option value="150">$150</option>
                        <option value="200">$200</option>
                        <option value="250">$250</option>
                        <option value="300">$300</option>
                        <option value="350">$350</option>
                        <option value="400">$400</option>
                        <option value="450">$450</option>
                        <option value="500">$500</option>
                        <option value="600">$600</option>
                        <option value="700">$700</option>
                        <option value="800">$800</option>
                        <option value="900">$900</option>
                        <option value="1000">$1,000</option>
                    </select>
                    <input type="number" id="inputCapitalManual" placeholder="Monto exacto..." step="any" min="0"
                           oninput="filtrarCapitalManual(this.value)"
                           style="width:125px; padding:7px 9px; border-radius:8px; border:1px solid #cbd5e1; background:#ffffff; color:#0f172a; font-size:12px; font-weight:700;">
                </div>

                <div style="display:grid; grid-template-columns:repeat(3, 1fr); gap:6px; text-align:center;">
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Clientes</div>
                        <div id="capKpiCli" style="font-size:13px; font-weight:900; color:#0f172a;">0</div>
                    </div>
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Prestado</div>
                        <div id="capKpiPres" style="font-size:13px; font-weight:900; color:#0f2b5c;">$0.00</div>
                    </div>
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Rendimiento</div>
                        <div id="capKpiRend" style="font-size:13px; font-weight:900; color:#16a34a;">0%</div>
                    </div>
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Total Crédito</div>
                        <div id="capKpiTot" style="font-size:12px; font-weight:900; color:#0f172a;">$0.00</div>
                    </div>
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Cobrado</div>
                        <div id="capKpiCob" style="font-size:12px; font-weight:900; color:#16a34a;">$0.00</div>
                    </div>
                    <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px 4px;">
                        <div style="font-size:10px; color:#64748b; font-weight:700;">Saldo</div>
                        <div id="capKpiSal" style="font-size:12px; font-weight:900; color:#dc2626;">$0.00</div>
                    </div>
                </div>
            </div>
            <script>
            let _capFiltroActual = 'TODOS';
            function seleccionarCapitalDropdown(val) {
                const inp = document.getElementById('inputCapitalManual');
                if (inp) inp.value = '';
                filtrarPorCapital(val);
            }
            function filtrarCapitalManual(val) {
                const sel = document.getElementById('selectCapitalDueno');
                const limpio = String(val || '').trim();
                if (!limpio) {
                    if (sel) sel.value = 'TODOS';
                    filtrarPorCapital('TODOS');
                    return;
                }
                if (sel) sel.value = 'TODOS';
                filtrarPorCapital(limpio);
            }
            function filtrarPorCapital(val) {
                _capFiltroActual = String(val || 'TODOS');
                const tag = document.getElementById('capResumenTag');
                if (tag) {
                    tag.innerText = _capFiltroActual === 'TODOS' ? 'Todos' : ('Capital $' + parseFloat(_capFiltroActual).toFixed(2).replace(/\.00$/, ''));
                }

                let cnt = 0, sCap = 0, sTot = 0, sCob = 0, sSal = 0;
                const valNum = parseFloat(_capFiltroActual);
                document.querySelectorAll('.item-cliente-dueno').forEach(el => {
                    const cap = parseFloat(el.dataset.capital || '0');
                    const tot = parseFloat(el.dataset.total || '0');
                    const cob = parseFloat(el.dataset.pagado || '0');
                    const sal = parseFloat(el.dataset.saldo || '0');
                    const match = (_capFiltroActual === 'TODOS') || (!isNaN(valNum) && Math.abs(cap - valNum) < 0.01);
                    el.style.display = match ? '' : 'none';
                    if (match) { cnt++; sCap += cap; sTot += tot; sCob += cob; sSal += sal; }
                });
                const rend = sTot > 0 ? Math.min(100, (sCob / sTot) * 100) : 0;
                document.getElementById('capKpiCli').innerText = cnt;
                document.getElementById('capKpiPres').innerText = '$' + sCap.toFixed(2);
                document.getElementById('capKpiTot').innerText = '$' + sTot.toFixed(2);
                document.getElementById('capKpiCob').innerText = '$' + sCob.toFixed(2);
                document.getElementById('capKpiSal').innerText = '$' + sSal.toFixed(2);
                document.getElementById('capKpiRend').innerText = rend.toFixed(1) + '%';
            }
            document.addEventListener('DOMContentLoaded', () => filtrarPorCapital('TODOS'));
            </script>

            <div id="listaClientesDueno">
            {% for c in clientes %}
                {% set tot_c = (c['monto_total'] or 0)|float %}
                {% set cap_c = (c['monto'] or 0)|float %}
                {% if cap_c <= 0 and tot_c > 0 %}{% set cap_c = (tot_c / 1.20)|round(2) %}{% endif %}
                {% set pag_c = (c['total_pagado'] or 0)|float %}
                {% set sal_c = tot_c - pag_c %}
                {% set pct_c = ((pag_c / tot_c) * 100)|round|int if tot_c > 0 else 0 %}
                <div class="client-card item-cliente-dueno" data-nombre="{{ (c['nombre'] or '')|lower }}" data-estado="{{ c['estado'] }}" data-capital="{{ '%.2f'|format(cap_c) }}" data-total="{{ '%.2f'|format(tot_c) }}" data-pagado="{{ '%.2f'|format(pag_c) }}" data-saldo="{{ '%.2f'|format(sal_c if sal_c > 0 else 0) }}">
                    <div class="client-header">
                        <div>
                            <div class="client-name">{{ c['nombre'] }}</div>
                            <div class="client-sub">{{ c['frecuencia'] }} • Cuota: ${{ "%.2f"|format(c['valor_cuota']) }} • Avance: {{ pct_c }}%</div>
                        </div>
                        <span class="badge-status {% if c['estado'] == 'Activo' %}status-activo{% elif c['estado'] == 'Inactivo' %}status-inactivo{% else %}status-bloqueado{% endif %}">
                            {{ 'Liquidado' if c['estado'] == 'Inactivo' else c['estado'] }}
                        </span>
                    </div>

                    <div class="progress-track">
                        <div class="progress-fill" style="width:{{ pct_c if pct_c <= 100 else 100 }}%;"></div>
                    </div>

                    <div class="client-financials">
                        <div>
                            <span class="fin-lbl">Total Crédito</span>
                            <span class="fin-val" style="color:#0f172a;">${{ "%.2f"|format(tot_c) }}</span>
                        </div>
                        <div>
                            <span class="fin-lbl">Cobrado</span>
                            <span class="fin-val" style="color:#16a34a;">${{ "%.2f"|format(pag_c) }}</span>
                        </div>
                        <div>
                            <span class="fin-lbl">Saldo</span>
                            <span class="fin-val" style="color:#dc2626;">${{ "%.2f"|format(sal_c if sal_c > 0 else 0) }}</span>
                        </div>
                    </div>

                    <div class="client-actions">
                        <button type="button" onclick="verExpedienteCliente({{ c['id'] }})" class="btn-adm" style="background:#0f2b5c; color:#ffffff; margin-right:auto;">
                            Expediente
                        </button>
                        {% if rutas_empresa|length > 1 %}
                        <button type="button" data-nombre="{{ c['nombre'] or '' }}" onclick="abrirModalTraslado({{ c['id'] }}, this.dataset.nombre)" class="btn-adm" style="background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe;">
                            Trasladar
                        </button>
                        {% endif %}
                        {% if c['estado'] != 'Inactivo' %}
                        <form action="/admin/cambiar-estado/{{ c['id'] }}" method="POST" style="display:inline;">
                            <button type="submit" class="btn-adm btn-toggle-status">
                                {% if c['estado'] == 'Activo' %}Bloquear{% else %}Activar{% endif %}
                            </button>
                        </form>
                        {% endif %}
                        <form action="/admin/eliminar-cliente/{{ c['id'] }}" method="POST" style="display:inline;" onsubmit="return confirmarFormDueno(event, 'Eliminar Cliente', '¿Seguro que deseas eliminar permanentemente este registro?');">
                            <button type="submit" class="btn-adm btn-delete-cust">Eliminar</button>
                        </form>
                    </div>
                </div>
            {% else %}
                <p style="text-align:center; color:#64748b; padding:20px 10px; font-size:12px; font-weight:600;">No hay registros para este filtro.</p>
            {% endfor %}
            </div>
        </div>

        </div>
        <div id="tab-sistema" class="dueno-tab-panel">

        <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:16px; padding:15px; margin-bottom:12px; text-align:left; box-shadow:0 3px 10px rgba(15,23,42,0.04);">
            <div style="font-size:12px; font-weight:900; color:#0f2b5c; text-transform:uppercase; letter-spacing:0.4px; margin-bottom:4px;">Identidad y Recibos (Solo Dueño)</div>
            <div style="font-size:11.5px; color:#64748b; margin-bottom:12px; line-height:1.4;">
                Define el nombre comercial, soporte y encabezado que aparecerán bloqueados en los tickets y WhatsApp de esta ruta.
            </div>
            <form action="/admin/guardar-identidad" method="POST" style="display:flex; flex-direction:column; gap:10px;">
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Nombre Comercial / Empresa</label>
                    <input type="text" name="empresa_nombre" value="{{ cfg_identidad['empresa_nombre'] }}" required
                           style="width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13.5px; font-weight:700; color:#0f172a;">
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Teléfono de Atención / Soporte</label>
                    <input type="text" name="empresa_telefono" value="{{ cfg_identidad['empresa_telefono'] }}" required
                           style="width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13.5px; font-weight:600; color:#0f172a;">
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Encabezado de Ticket / WhatsApp</label>
                    <input type="text" name="ticket_encabezado" value="{{ cfg_identidad['ticket_encabezado'] }}" required
                           style="width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13px; font-weight:600; color:#0f172a;">
                </div>
                <button type="submit" style="width:100%; padding:11px; background:#0f2b5c; color:#ffffff; border:none; border-radius:10px; font-weight:800; font-size:13px; cursor:pointer; margin-top:2px;">
                    Guardar Identidad de Ruta
                </button>
            </form>
        </div>

        <div style="background:#ffffff; border:1px solid #cbd5e1; border-radius:16px; padding:15px; margin-top:14px;">
            <div style="font-size:12px; font-weight:900; color:#0f2b5c; text-transform:uppercase; letter-spacing:0.4px; margin-bottom:4px;">Respaldo de Seguridad Diario</div>
            <div style="font-size:11.5px; color:#475569; margin-bottom:10px; line-height:1.4;">
                Descarga una copia completa en archivo de todos tus clientes, pagos, movimientos y balances.
            </div>
            <a href="/api/exportar_pdf" target="_blank" style="display:block; width:100%; text-align:center; padding:12px; background:#0f2b5c; color:#ffffff; border-radius:10px; text-decoration:none; font-weight:800; font-size:13px; margin-bottom:8px;">
                Reporte de Cartera (PDF)
            </a>
            <a href="/api/exportar_excel" style="display:block; width:100%; padding:11px; margin-top:8px; background:#15803d; color:#ffffff; text-decoration:none; border-radius:10px; font-size:12.5px; font-weight:800; text-align:center;">
                Exportar Cartera a Excel (.csv)
            </a>
        </div>
    </div>

    </div>
    <div id="modalFormatearBD" onclick="this.style.display='none'"
         style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(15,23,42,0.75); z-index:9999; align-items:center; justify-content:center; padding:16px;">
        <div onclick="event.stopPropagation()"
             style="background:#ffffff; width:100%; max-width:350px; border-radius:16px; overflow:hidden; box-shadow:0 20px 40px rgba(0,0,0,0.3); text-align:left;">
            <div style="background:#be123c; color:#ffffff; padding:14px 16px; font-weight:900; font-size:15px;">
                Confirmar Reinicio Total
            </div>
            <div style="padding:16px;">
                <p style="font-size:12.5px; color:#334155; margin:0 0 10px 0; line-height:1.45;">
                    Esta acción borrará permanentemente todos los <b>clientes, pagos, balances y cierres</b>. Escribe <b>FORMATEAR</b> para continuar:
                </p>
                <input type="text" id="inputConfirmFormateo" placeholder="Escribe FORMATEAR"
                       style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:14px; font-weight:800; text-transform:uppercase; margin-bottom:14px;">
                <div style="display:flex; gap:8px;">
                    <button type="button" onclick="document.getElementById('modalFormatearBD').style.display='none'"
                            style="flex:1; padding:11px; background:#e2e8f0; color:#334155; border:none; border-radius:10px; font-weight:800; cursor:pointer;">
                        Cancelar
                    </button>
                    <button type="button" id="btnEjecutarFormateo" onclick="ejecutarFormateoBD()"
                            style="flex:1.4; padding:11px; background:#e11d48; color:#ffffff; border:none; border-radius:10px; font-weight:800; cursor:pointer;">
                        Borrar Todo
                    </button>
                </div>
            </div>
        </div>
    </div>

    <script>
const MONEDA_SIMBOLO = "{{ moneda }}";

    function fmtMoneda(val) {
        return MONEDA_SIMBOLO + Number(val || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }

    function _fechaLocalISO(d) {
        return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    }

    function setRangoRapido(dias) {
        const hoy = new Date();
        const ini = new Date();
        ini.setDate(hoy.getDate() - dias);
        document.getElementById('repHasta').value = _fechaLocalISO(hoy);
        document.getElementById('repDesde').value = _fechaLocalISO(ini);
        consultarReporteRango();
    }

    function consultarReporteRango() {
        const desde = document.getElementById('repDesde').value;
        const hasta = document.getElementById('repHasta').value;
        if (!desde || !hasta) { mostrarAvisoDueno('Selecciona ambas fechas.'); return; }
        const btn = document.getElementById('btnConsultarRango');
        btn.disabled = true; btn.innerText = 'Consultando...';

        fetch('/api/reporte-rango?desde=' + encodeURIComponent(desde) + '&hasta=' + encodeURIComponent(hasta))
        .then(r => r.json())
        .then(res => {
            btn.disabled = false; btn.innerText = 'Consultar Periodo';
            if (res.status !== 'ok') { mostrarAvisoDueno(res.message || 'Error al consultar.'); return; }
            document.getElementById('repValRecaudado').innerText = fmtMoneda(res.recaudado);
            document.getElementById('repValColocado').innerText = fmtMoneda(res.colocado);
            document.getElementById('repValGastos').innerText = fmtMoneda(res.gastos);
            const elNeto = document.getElementById('repValNeto');
            elNeto.innerText = fmtMoneda(res.flujo_neto);
            elNeto.style.color = res.flujo_neto >= 0 ? '#0284c7' : '#dc2626';
            document.getElementById('repValCapRec').innerText = fmtMoneda(res.capital_recuperado || 0);
            document.getElementById('repValIntGan').innerText = fmtMoneda(res.interes_ganado || 0);
            document.getElementById('repValGanRet').innerText = fmtMoneda(res.ganancia_retirable || 0);
            document.getElementById('repValFondoMs').innerText = fmtMoneda(res.fondo_microseguros || 0);
            document.getElementById('resReporteRango').style.display = 'grid';
        })
        .catch(() => {
            btn.disabled = false; btn.innerText = 'Consultar Periodo';
            mostrarAvisoDueno('Error de conexión con el servidor.');
        });
    }

function cambiarTabDueno(tab) {
    document.querySelectorAll('.dueno-tab-panel').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('.dueno-tab-btn').forEach(b => b.classList.remove('active'));
    const panel = document.getElementById('tab-' + tab);
    const btn = document.getElementById('btn-tab-' + tab);
    if (panel) panel.classList.add('active');
    if (btn) btn.classList.add('active');
    try { sessionStorage.setItem('avanta_dueno_tab', tab); } catch(e) {}
}
document.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(window.location.search);
    if (params.has('estado')) {
        cambiarTabDueno('cartera');
    } else {
        try {
            const saved = sessionStorage.getItem('avanta_dueno_tab');
            if (saved && document.getElementById('tab-' + saved)) cambiarTabDueno(saved);
        } catch(e) {}
    }
});
    
    let estadoFiltroDueno = 'Todos';

    function cambiarFiltroEstadoDueno(estado, btn) {
        estadoFiltroDueno = estado;
        document.querySelectorAll('.filter-bar .btn-filter').forEach(b => b.classList.remove('active'));
        if (btn) btn.classList.add('active');
        filtrarClientesDueno();
    }

    function toggleNoRecaudados() {
        const panel = document.getElementById('panelNoRecaudados');
        const ico = document.getElementById('iconoNoRecaudados');
        if (!panel) return;
        const abrir = (panel.style.display === 'none');
        panel.style.display = abrir ? 'block' : 'none';
        if (ico) ico.innerText = abrir ? '▲' : '▼';
    }

    function filtrarClientesDueno() {
        const q = (document.getElementById('buscadorDueno').value || '').toLowerCase().trim();
        let visibles = 0;
        document.querySelectorAll('.item-cliente-dueno').forEach(card => {
            const nom = card.getAttribute('data-nombre') || '';
            const est = card.getAttribute('data-estado') || '';
            const mostrar = (!q || nom.includes(q)) && (estadoFiltroDueno === 'Todos' || est === estadoFiltroDueno);
            card.style.display = mostrar ? 'block' : 'none';
            if (mostrar) visibles++;
        });
        const pill = document.getElementById('contadorClientesDueno');
        if (pill) pill.innerText = visibles + ' registros';
    }

    function ejecutarFormateoBD() {
        const palabra = document.getElementById('inputConfirmFormateo').value.trim();
        const btn = document.getElementById('btnEjecutarFormateo');
        btn.disabled = true;
        btn.innerText = 'Formateando...';

        fetch('/api/formatear_bd', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ confirmacion: palabra })
        })
        .then(r => r.json())
        .then(res => {
            if (res.status === 'ok') {
                mostrarAvisoDueno(res.message);
                window.location.reload();
            } else {
                mostrarAvisoDueno(res.message || 'No se pudo formatear.');
                btn.disabled = false;
                btn.innerText = 'Borrar Todo';
            }
        })
        .catch(() => {
            mostrarAvisoDueno('Error de conexión con el servidor.');
            btn.disabled = false;
            btn.innerText = 'Borrar Todo';
        });
    }

    function abrirModalCapital(tipo) {
        document.getElementById('tipoMovCapital').value = tipo;
        const titulos = {
            'INYECCION': { txt: 'Inyectar Capital', bg: '#0f2b5c' },
            'RETIRO': { txt: 'Retirar Capital', bg: '#b91c1c' },
            'RETIRO_GANANCIA': { txt: 'Retirar Ganancia Neta', bg: '#059669' },
            'RETIRO_SEGURO': { txt: 'Retirar Fondo Microseguros', bg: '#7c3aed' }
        };
        const cfg = titulos[tipo] || titulos['INYECCION'];
        const elTit = document.getElementById('tituloModalCapital');
        elTit.innerText = cfg.txt;
        elTit.style.background = cfg.bg;
        document.getElementById('montoMovCapital').value = '';
        document.getElementById('conceptoMovCapital').value = '';
        document.getElementById('modalCapitalDueno').style.display = 'flex';
    }

    function guardarMovimientoCapital() {
        const tipo = document.getElementById('tipoMovCapital').value;
        const monto = parseFloat(document.getElementById('montoMovCapital').value || '0');
        const concepto = document.getElementById('conceptoMovCapital').value.trim();
        if (!monto || monto <= 0) { mostrarAvisoDueno('Ingresa un monto válido.'); return; }
        const btn = document.getElementById('btnGuardarCapital');
        btn.disabled = true; btn.innerText = 'Guardando...';

        fetch('/api/movimiento_capital', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tipo: tipo, monto: monto, concepto: concepto })
        })
        .then(r => r.json())
        .then(res => {
            if (res.status === 'ok') { window.location.reload(); }
            else { mostrarAvisoDueno(res.message || 'Error al registrar movimiento.'); btn.disabled = false; btn.innerText = 'Confirmar'; }
        })
        .catch(() => { mostrarAvisoDueno('Error de conexión.'); btn.disabled = false; btn.innerText = 'Confirmar'; });
    }

    function verExpedienteCliente(cid) {
        document.getElementById('bodyExpedienteDueno').innerHTML = '<div style="text-align:center; padding:30px; color:#64748b; font-weight:700;">Cargando expediente y fotos...</div>';
        document.getElementById('modalExpedienteDueno').style.display = 'flex';

        fetch('/api/expediente_cliente/' + cid)
        .then(r => r.json())
        .then(res => {
            if (res.status !== 'ok') {
                document.getElementById('bodyExpedienteDueno').innerHTML = '<div style="color:#dc2626; padding:20px; text-align:center;">No se pudo cargar el expediente.</div>';
                return;
            }
            const c = res.cliente;
            const cuotas = res.cuotas || [];
            const historial = res.historial || [];
            const resHist = res.resumen_historial || { total_prestado: 0, total_abonado: 0, cantidad: 0 };
            document.getElementById('tituloExpedienteDueno').innerText = c.nombre || 'Expediente';

            let fotosHtml = '';
            if (c.foto_cedula) {
                fotosHtml += `<div style="flex:1; min-width:130px;"><div style="font-size:10px; font-weight:800; color:#475569; margin-bottom:4px;">CÉDULA (FRENTE)</div><a href="${c.foto_cedula}" target="_blank"><img src="${c.foto_cedula}" style="width:100%; height:115px; object-fit:cover; border-radius:10px; border:1px solid #cbd5e1;"></a></div>`;
            }
            if (c.foto_negocio) {
                fotosHtml += `<div style="flex:1; min-width:130px;"><div style="font-size:10px; font-weight:800; color:#475569; margin-bottom:4px;">CÉDULA (REVERSO)</div><a href="${c.foto_negocio}" target="_blank"><img src="${c.foto_negocio}" style="width:100%; height:115px; object-fit:cover; border-radius:10px; border:1px solid #cbd5e1;"></a></div>`;
            }

            let historialHtml = historial.map(h => {
                const bgEst = h.estado === 'Activo' ? '#dbeafe; color:#1d4ed8;' : (h.estado === 'Liquidado' ? '#dcfce7; color:#15803d;' : '#fee2e2; color:#b91c1c;');
                const borde = h.es_actual ? '2px solid #0f2b5c;' : '1px solid #e2e8f0;';
                return `
                    <div onclick="verExpedienteCliente(${h.id})" style="cursor:pointer; background:#ffffff; border:${borde} border-radius:10px; padding:8px 10px; margin-bottom:6px; display:flex; justify-content:space-between; align-items:center; font-size:11.5px;">
                        <div>
                            <div style="font-weight:800; color:#0f172a;">Inicio: ${h.fecha_inicio || 'N/A'} ${h.es_actual ? '<span style="font-size:9.5px; color:#0f2b5c;">(Viendo)</span>' : ''}</div>
                            <div style="font-size:10.5px; color:#64748b;">${h.cuotas_pagadas}/${h.cuotas} cuotas (${h.frecuencia})</div>
                            <span style="display:inline-block; margin-top:3px; padding:2px 7px; border-radius:99px; font-size:9.5px; font-weight:800; background:${bgEst}">${h.estado.toUpperCase()}</span>
                        </div>
                        <div style="text-align:right; line-height:1.35;">
                            <div style="font-size:10.5px; color:#475569;">Prestado: <b>$${parseFloat(h.monto || 0).toFixed(2)}</b></div>
                            <div style="font-size:10.5px; color:#16a34a;">Abonado: <b>$${parseFloat(h.abonado || 0).toFixed(2)}</b></div>
                            <div style="font-weight:900; color:#0f2b5c;">Saldo: $${parseFloat(h.saldo || 0).toFixed(2)}</div>
                        </div>
                    </div>`;
            }).join('');

            let cuotasHtml = cuotas.map(q => {
                const pagado = Number(q.pagado || 0) === 1;
                const abono = parseFloat(q.valor_pagado || 0);
                const badge = pagado
                    ? '<span style="background:#dcfce7; color:#15803d; font-size:10px; font-weight:800; padding:2px 6px; border-radius:5px;">PAGADA</span>'
                    : (abono > 0
                        ? '<span style="background:#fef3c7; color:#b45309; font-size:10px; font-weight:800; padding:2px 6px; border-radius:5px;">ABONO $' + abono.toFixed(2) + '</span>'
                        : '<span style="background:#f1f5f9; color:#475569; font-size:10px; font-weight:800; padding:2px 6px; border-radius:5px;">PENDIENTE</span>');
                return `
                    <div style="display:flex; justify-content:space-between; align-items:center; padding:7px 9px; border-bottom:1px solid #e2e8f0; font-size:11.5px;">
                        <div>
                            <b>Cuota #${q.numero_cuota}</b> • <span style="color:#64748b;">${q.fecha || ''}</span>
                            ${q.fecha_pago_real ? `<div style="font-size:10px; color:#16a34a;">Cobrado: ${q.fecha_pago_real}</div>` : ''}
                        </div>
                        <div style="text-align:right;">
                            <div style="font-weight:800;">$${parseFloat(q.valor || 0).toFixed(2)}</div>
                            ${badge}
                            ${(pagado || abono > 0) ? `<button type="button" onclick="revertirPagoExpediente(${q.id}, ${c.id})" style="margin-top:4px; background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:5px; padding:2px 6px; font-size:9.5px; font-weight:800; cursor:pointer;">Revertir</button>` : ''}
                        </div>
                    </div>`;
            }).join('');

            const telClean = (c.telefono || '').replace(/\\D/g, '');
            const telWa = telClean.startsWith('593') ? telClean : ('593' + telClean.replace(/^0+/, ''));
            const waBtn = telClean ? `<a href="whatsapp://send?phone=${telWa}" style="display:inline-block; margin-top:6px; padding:6px 12px; background:#16a34a; color:#fff; border-radius:8px; text-decoration:none; font-size:11.5px; font-weight:800;">Abrir WhatsApp: ${c.telefono}</a>` : '';
            const latStr = (c.latitud || '').trim();
            const lonStr = (c.longitud || '').trim();
            const hasGps = (latStr !== '' && lonStr !== '' && latStr !== '0' && lonStr !== '0');
            const mapsUrl = hasGps ? ('https://maps.google.com/?q=' + encodeURIComponent(latStr + ',' + lonStr)) : '';
            const gpsBtn = hasGps
                ? `<a href="${mapsUrl}" target="_blank" style="display:inline-block; margin-top:6px; margin-left:6px; padding:6px 12px; background:#2563eb; color:#fff; border-radius:8px; text-decoration:none; font-size:11.5px; font-weight:800;">Ubicar GPS</a>`
                : `<span style="display:inline-block; margin-top:6px; margin-left:6px; padding:5px 9px; background:#e2e8f0; color:#475569; border-radius:8px; font-size:11px; font-weight:700;">Sin GPS</span>`;
            const gpsSetBtn = `<button type="button" onclick="actualizarGpsCliente(${c.id})" style="display:block; width:100%; margin-top:8px; padding:7px; background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; border-radius:8px; font-size:11px; font-weight:800; cursor:pointer;">Capturar / Actualizar Ubicación GPS Actual</button>`;

            document.getElementById('bodyExpedienteDueno').innerHTML = `
                <div style="background:#f8fafc; padding:11px; border-radius:11px; border:1px solid #e2e8f0; font-size:12px; margin-bottom:12px; line-height:1.5;">
                    <div><b>Cédula:</b> ${c.identificacion || 'No registrada'}</div>
                    <div><b>Dirección:</b> ${c.direccion || 'Sin dirección'}</div>
                    <div><b>Referencia:</b> ${c.referencia || 'Sin referencia'}</div>
                    <div><b>Crédito:</b> $${parseFloat(c.monto_total || 0).toFixed(2)} (${c.cuotas || 0} cuotas • ${c.frecuencia || 'Diaria'})</div>
                    ${waBtn}${gpsBtn}${gpsSetBtn}
                </div>
                ${fotosHtml ? `<div style="display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px;">${fotosHtml}</div>` : '<div style="font-size:11px; color:#94a3b8; text-align:center; margin-bottom:10px;">Sin fotos adjuntas en este expediente.</div>'}

                <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:11px; padding:10px; margin-bottom:12px;">
                    <div style="font-size:11px; font-weight:900; color:#0f2b5c; text-transform:uppercase; margin-bottom:8px;">Historial de Créditos (${resHist.cantidad})</div>
                    <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px; margin-bottom:8px;">
                        <div style="background:#ffffff; border:1px solid #e2e8f0; border-radius:8px; padding:6px; text-align:center;">
                            <div style="font-size:9.5px; color:#64748b; font-weight:800;">TOTAL PRESTADO</div>
                            <div style="font-size:14px; font-weight:900; color:#0f172a;">$${parseFloat(resHist.total_prestado || 0).toFixed(2)}</div>
                        </div>
                        <div style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:8px; padding:6px; text-align:center;">
                            <div style="font-size:9.5px; color:#15803d; font-weight:800;">TOTAL ABONADO</div>
                            <div style="font-size:14px; font-weight:900; color:#16a34a;">$${parseFloat(resHist.total_abonado || 0).toFixed(2)}</div>
                        </div>
                    </div>
                    <div style="max-height:150px; overflow-y:auto;">
                        ${historialHtml || '<div style="text-align:center; color:#94a3b8; font-size:11px; padding:6px;">Sin historial adicional.</div>'}
                    </div>
                </div>

                <div style="font-size:11px; font-weight:900; color:#0f2b5c; text-transform:uppercase; margin-bottom:6px;">Cronograma de Cuotas (${cuotas.length})</div>
                <div style="max-height:210px; overflow-y:auto; border:1px solid #e2e8f0; border-radius:10px; background:#ffffff;">
                    ${cuotasHtml || '<div style="padding:12px; text-align:center; color:#94a3b8; font-size:11.5px;">Sin cuotas registradas.</div>'}
                </div>
            `;
        })
        .catch(() => {
            document.getElementById('bodyExpedienteDueno').innerHTML = '<div style="color:#dc2626; padding:20px; text-align:center;">Error de conexión con el servidor.</div>';
        });
    }

    function revertirPagoExpediente(pagoId, cid) {
        fetch('/api/anular_pago/' + pagoId, { method: 'POST' })
        .then(r => r.json())
        .then(res => {
            if (res.status === 'ok') {
                mostrarAvisoDueno('Abono revertido correctamente.');
                verExpedienteCliente(cid);
            } else {
                mostrarAvisoDueno(res.message || 'No se pudo revertir el pago.', true);
            }
        })
        .catch(() => mostrarAvisoDueno('Error de conexión al revertir el pago.', true));
    }

    function actualizarGpsCliente(cid) {
    if (!navigator.geolocation) {
        mostrarAvisoDueno('Este navegador no soporta geolocalización GPS.');
        return;
    }
    navigator.geolocation.getCurrentPosition(
        pos => {
            const lat = pos.coords.latitude.toFixed(6);
            const lon = pos.coords.longitude.toFixed(6);
            fetch('/api/actualizar_gps_cliente', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ cliente_id: cid, latitud: lat, longitud: lon })
            })
            .then(r => r.json())
            .then(res => {
                if (res.status === 'ok') {
                    mostrarAvisoDueno('Ubicación GPS guardada (' + lat + ', ' + lon + ')');
                    verExpedienteCliente(cid);
                } else {
                    mostrarAvisoDueno(res.message || 'No se pudo guardar el GPS.');
                }
            })
            .catch(() => mostrarAvisoDueno('Error de conexión al guardar GPS.'));
        },
        () => mostrarAvisoDueno('No se pudo obtener el GPS. Verifica los permisos de ubicación en tu teléfono.'),
        { enableHighAccuracy: true, timeout: 10000 }
    );
}

    </script>
        <div id="modalCapitalDueno" onclick="this.style.display='none'"
            style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(15,23,42,0.75); z-index:9999; align-items:center; justify-content:center; padding:16px;">
        <div onclick="event.stopPropagation()"
             style="background:#ffffff; width:100%; max-width:350px; border-radius:16px; overflow:hidden; box-shadow:0 20px 40px rgba(0,0,0,0.3); text-align:left;">
            <div id="tituloModalCapital" style="background:#0f2b5c; color:#ffffff; padding:14px 16px; font-weight:900; font-size:15px;">
                Inyectar Capital
            </div>
            <div style="padding:16px;">
                <input type="hidden" id="tipoMovCapital" value="INYECCION">
                <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Monto ($)</label>
                <input type="number" step="0.01" id="montoMovCapital" placeholder="0.00"
                       style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:16px; font-weight:800; margin-bottom:10px;">
                <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Concepto / Motivo</label>
                <input type="text" id="conceptoMovCapital" placeholder="Ej. Aporte de capital / Retiro utilidad"
                       style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13px; margin-bottom:14px;">
                <div style="display:flex; gap:8px;">
                    <button type="button" onclick="document.getElementById('modalCapitalDueno').style.display='none'"
                            style="flex:1; padding:11px; background:#e2e8f0; color:#334155; border:none; border-radius:10px; font-weight:800; cursor:pointer;">
                        Cancelar
                    </button>
                    <button type="button" id="btnGuardarCapital" onclick="guardarMovimientoCapital()"
                            style="flex:1.4; padding:11px; background:#0f2b5c; color:#ffffff; border:none; border-radius:10px; font-weight:800; cursor:pointer;">
                        Confirmar
                    </button>
                </div>
            </div>
        </div>
    </div>

    <div id="modalExpedienteDueno" onclick="this.style.display='none'"
        style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(15,23,42,0.78); z-index:9999; align-items:center; justify-content:center; padding:14px;">
        <div onclick="event.stopPropagation()"
             style="background:#ffffff; width:100%; max-width:420px; max-height:90vh; display:flex; flex-direction:column; border-radius:16px; overflow:hidden; box-shadow:0 22px 45px rgba(0,0,0,0.35); text-align:left;">
            <div style="background:#0f2b5c; color:#ffffff; padding:13px 16px; display:flex; justify-content:space-between; align-items:center;">
                <span id="tituloExpedienteDueno" style="font-weight:900; font-size:15px;">Expediente</span>
                <button type="button" onclick="document.getElementById('modalExpedienteDueno').style.display='none'"
                        style="background:rgba(255,255,255,0.18); color:#fff; border:none; border-radius:8px; padding:4px 10px; font-weight:800; cursor:pointer;">✕</button>
            </div>
            <div id="bodyExpedienteDueno" style="padding:14px; overflow-y:auto;"></div>
        </div>
    </div>
    <div id="modalTrasladarCliente" onclick="this.style.display='none'"
         style="display:none; position:fixed; inset:0; background:rgba(15,23,42,0.75); z-index:9999; align-items:center; justify-content:center; padding:16px;">
        <form method="POST" action="/admin/trasladar-cliente" onclick="event.stopPropagation()"
              style="background:#ffffff; width:100%; max-width:350px; border-radius:16px; overflow:hidden; box-shadow:0 20px 40px rgba(0,0,0,0.3); text-align:left;">
            <div style="background:#0f2b5c; color:#ffffff; padding:14px 16px; font-weight:900; font-size:15px;">
                Trasladar Cliente de Ruta
            </div>
            <div style="padding:16px;">
                <input type="hidden" name="cliente_id" id="trasladoCliId">
                <div id="trasladoCliNombre" style="font-size:13.5px; font-weight:800; color:#0f172a; margin-bottom:10px;"></div>
                <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Ruta Destino</label>
                <select name="nueva_ruta_id" required style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13px; font-weight:800; margin-bottom:14px;">
                    {% for rt in rutas_empresa %}
                        {% if rt['id'] != ruta_id_actual %}
                        <option value="{{ rt['id'] }}">{{ rt['nombre'] }}</option>
                        {% endif %}
                    {% endfor %}
                </select>
                <div style="display:flex; gap:8px;">
                    <button type="button" onclick="document.getElementById('modalTrasladarCliente').style.display='none'"
                            style="flex:1; padding:11px; background:#e2e8f0; color:#334155; border:none; border-radius:10px; font-weight:800; cursor:pointer;">Cancelar</button>
                    <button type="submit"
                            style="flex:1.4; padding:11px; background:#0f2b5c; color:#ffffff; border:none; border-radius:10px; font-weight:800; cursor:pointer;">Confirmar Traslado</button>
                </div>
            </div>
        </form>
    </div>
    <script>
    function abrirModalTraslado(cid, nombre) {
        document.getElementById('trasladoCliId').value = cid;
        document.getElementById('trasladoCliNombre').innerText = 'Cliente: ' + nombre;
        document.getElementById('modalTrasladarCliente').style.display = 'flex';
    }
    </script>

    <script>
    function confirmarFormDueno(e, titulo, mensaje) {
        e.preventDefault();
        const form = e.target;
        const prev = document.getElementById('modalConfirmDueno');
        if (prev) prev.remove();
        document.body.insertAdjacentHTML('beforeend', `
            <div id="modalConfirmDueno" style="position:fixed; inset:0; background:rgba(15,23,42,0.72); backdrop-filter:blur(4px); z-index:99999; display:flex; align-items:center; justify-content:center; padding:18px;">
                <div style="background:#ffffff; border-radius:18px; width:100%; max-width:340px; padding:22px 18px; text-align:center; box-shadow:0 20px 40px rgba(0,0,0,0.3);">
                    <div style="width:50px; height:50px; border-radius:50%; margin:0 auto 12px auto; display:flex; align-items:center; justify-content:center; background:#fee2e2; color:#dc2626; font-size:22px; font-weight:900;">!</div>
                    <h3 style="margin:0 0 6px 0; font-size:16px; font-weight:900; color:#0f172a;">${titulo}</h3>
                    <p style="margin:0 0 18px 0; font-size:12.5px; color:#475569; line-height:1.45;">${mensaje}</p>
                    <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                        <button type="button" onclick="document.getElementById('modalConfirmDueno').remove()" style="padding:11px; border-radius:10px; border:1px solid #cbd5e1; background:#f8fafc; color:#334155; font-weight:800; font-size:13px; cursor:pointer;">Cancelar</button>
                        <button type="button" id="btnOkConfirmDueno" style="padding:11px; border-radius:10px; border:none; background:#dc2626; color:#ffffff; font-weight:800; font-size:13px; cursor:pointer;">Confirmar</button>
                    </div>
                </div>
            </div>
        `);
        document.getElementById('btnOkConfirmDueno').onclick = () => {
            document.getElementById('modalConfirmDueno').remove();
            form.submit();
        };
        return false;
    }

    function mostrarAvisoDueno(mensaje, esError = false) {
        const prev = document.getElementById('modalAvisoDueno');
        if (prev) prev.remove();
        document.body.insertAdjacentHTML('beforeend', `
            <div id="modalAvisoDueno" style="position:fixed; inset:0; background:rgba(15,23,42,0.72); backdrop-filter:blur(4px); z-index:99999; display:flex; align-items:center; justify-content:center; padding:18px;">
                <div style="background:#ffffff; border-radius:18px; width:100%; max-width:330px; padding:22px 18px; text-align:center; box-shadow:0 20px 40px rgba(0,0,0,0.3);">
                    <div style="width:48px; height:48px; border-radius:50%; margin:0 auto 12px auto; display:flex; align-items:center; justify-content:center; background:${esError ? '#fee2e2' : '#dcfce7'}; color:${esError ? '#dc2626' : '#16a34a'}; font-size:20px; font-weight:900;">${esError ? '✕' : '✓'}</div>
                    <p style="margin:0 0 18px 0; font-size:13px; font-weight:700; color:#0f172a; line-height:1.45;">${mensaje}</p>
                    <button type="button" onclick="document.getElementById('modalAvisoDueno').remove()" style="width:100%; padding:11px; border-radius:10px; border:none; background:#0f2b5c; color:#ffffff; font-weight:800; font-size:13px; cursor:pointer;">Aceptar</button>
                </div>
            </div>
        `);
    }

    function formatearDistanciaGps(metros) {
    if (metros === null || metros === undefined) {
        return '<span style="background:#f1f5f9; color:#64748b; padding:2px 7px; border-radius:6px; font-size:10.5px; font-weight:700;">Local sin GPS base</span>';
    }
    if (metros <= 80) {
        return `<span style="background:#dcfce7; color:#15803d; padding:2px 7px; border-radius:6px; font-size:10.5px; font-weight:800;">✓ En el local (${metros} m)</span>`;
    }
    if (metros <= 250) {
        return `<span style="background:#fef3c7; color:#b45309; padding:2px 7px; border-radius:6px; font-size:10.5px; font-weight:800;">⚠ A ${metros} m del local</span>`;
    }
    const distTxt = metros >= 1000 ? (metros / 1000).toFixed(2) + ' km' : metros + ' m';
    return `<span style="background:#fee2e2; color:#b91c1c; padding:2px 7px; border-radius:6px; font-size:10.5px; font-weight:800;">🚨 Fuera de zona (${distTxt})</span>`;
}

function cargarAuditoriaGps() {
    const cont = document.getElementById('listaAuditoriaGps');
    const inpFecha = document.getElementById('filtroFechaGps');
    if (!cont) return;
    if (inpFecha && !inpFecha.value) {
        const hoy = new Date(Date.now() - (5 * 3600 * 1000)).toISOString().slice(0, 10);
        inpFecha.value = hoy;
    }
    const fecha = inpFecha ? inpFecha.value : '';
    const rutaUrlGps = new URLSearchParams(window.location.search).get('ruta') || '';
    fetch('/api/auditoria-gps?fecha=' + encodeURIComponent(fecha) + '&ruta=' + encodeURIComponent(rutaUrlGps))
        .then(r => r.json())
        .then(res => {
            if (res.status !== 'ok' || !res.visitas || res.visitas.length === 0) {
                cont.innerHTML = '<div style="text-align:center; padding:14px; font-size:12px; color:#94a3b8;">Sin visitas o cobros GPS registrados en esta fecha.</div>';
                return;
            }
            cont.innerHTML = res.visitas.map(v => {
                const esPago = v.tipo === 'PAGO';
                const badgeTipo = esPago
                    ? `<span style="background:#dcfce7; color:#166534; font-weight:800; font-size:10.5px; padding:2px 7px; border-radius:6px;">PAGO +$${Number(v.monto).toFixed(2)}</span>`
                    : `<span style="background:#fee2e2; color:#991b1b; font-weight:800; font-size:10.5px; padding:2px 7px; border-radius:6px;">NO PAGO</span>`;
                const hora = (v.fecha_hora || '').slice(11, 16) || '--:--';
                const tieneCoords = v.lat && v.lon;
                const btnMapa = tieneCoords
                    ? `<a href="https://www.google.com/maps?q=${encodeURIComponent(v.lat + ',' + v.lon)}" target="_blank" rel="noopener"
                          style="background:#0f2b5c; color:#ffffff; text-decoration:none; font-size:11px; font-weight:800; padding:5px 9px; border-radius:8px; white-space:nowrap;">
                          Ver Mapa
                       </a>`
                    : `<span style="font-size:10.5px; color:#94a3b8; font-weight:700;">Sin señal GPS</span>`;

                return `
                    <div style="border:1px solid #e2e8f0; border-radius:12px; padding:10px 12px; background:#f8fafc; display:flex; justify-content:space-between; align-items:center; gap:10px;">
                        <div style="min-width:0;">
                            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:3px;">
                                <strong style="font-size:13px; color:#0f172a;">${v.cliente}</strong>
                                ${badgeTipo}
                                <span style="font-size:11px; color:#64748b; font-weight:700;">${hora}</span>
                            </div>
                            <div style="font-size:11.5px; color:#475569; margin-bottom:5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
                                ${v.detalle || 'Gestión registrada'}
                            </div>
                            <div>${tieneCoords ? formatearDistanciaGps(v.distancia_m) : ''}</div>
                        </div>
                        <div>${btnMapa}</div>
                    </div>
                `;
            }).join('');
        })
        .catch(() => {
            cont.innerHTML = '<div style="text-align:center; padding:12px; font-size:12px; color:#ef4444;">Error al cargar la auditoría GPS.</div>';
        });
}

document.addEventListener('DOMContentLoaded', cargarAuditoriaGps);

    </script>
</body>
</html>
"""

HTML_RUTAS = """
<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Consola Multiruta</title>
    <style>
        * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 0; }
        body { background: #f1f5f9; color: #0f172a; padding: 14px 14px 40px 14px; min-height: 100vh; }
        .container { max-width: 620px; margin: 0 auto; }
        .hero-header {
            background: linear-gradient(135deg, #0f2b5c 0%, #1e40af 100%);
            color: #ffffff;
            padding: 16px;
            border-radius: 18px;
            margin-bottom: 14px;
            box-shadow: 0 10px 25px rgba(15, 43, 92, 0.22);
        }
        .hero-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
        .brand-box { display: flex; align-items: center; gap: 11px; }
        .logo-a {
            width: 42px; height: 42px; border-radius: 12px;
            background: rgba(255, 255, 255, 0.14);
            border: 1px solid rgba(255, 255, 255, 0.25);
            display: flex; align-items: center; justify-content: center; flex-shrink: 0;
        }
        .hero-actions { display: flex; gap: 7px; }
        .btn-hero {
            padding: 8px 12px; border-radius: 10px; font-weight: 800; font-size: 12px;
            border: none; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 5px;
        }
        .btn-new { background: #16a34a; color: #ffffff; }
        .btn-exit { background: rgba(255,255,255,0.16); color: #ffffff; border: 1px solid rgba(255,255,255,0.2); }
        .status-strip {
            background: rgba(15, 23, 42, 0.28);
            border-radius: 10px;
            padding: 8px 12px;
            display: flex; justify-content: space-between; align-items: center;
            font-size: 11.5px; font-weight: 700;
        }
        .search-box {
            width: 100%; padding: 12px 14px; border-radius: 12px;
            border: 1px solid #cbd5e1; font-size: 13.5px; margin-bottom: 12px;
            background: #ffffff; box-shadow: 0 2px 6px rgba(15,23,42,0.03);
        }
        .section-card {
            background: #ffffff; border-radius: 16px; padding: 14px;
            border: 1px solid #e2e8f0; box-shadow: 0 4px 14px rgba(15,23,42,0.04);
        }
        .section-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
        .section-head h3 { font-size: 14px; font-weight: 900; color: #0f2b5c; }
        .count-pill { background: #e0e7ff; color: #1e40af; font-weight: 800; font-size: 11px; padding: 3px 9px; border-radius: 99px; }
        .ruta-card {
            display: flex; align-items: stretch; border-radius: 13px; overflow: hidden;
            border: 1px solid #e2e8f0; margin-bottom: 9px; background: #f8fafc;
            transition: transform 0.12s ease;
        }
        .ruta-link {
            flex: 1; padding: 12px 14px; text-decoration: none; color: #0f172a;
            display: flex; justify-content: space-between; align-items: center; gap: 8px;
        }
        .ruta-title { font-weight: 900; font-size: 14px; color: #0f2b5c; }
        .ruta-sub { font-size: 11px; color: #64748b; margin-top: 2px; font-weight: 600; }
        .badge-activa { background: #dcfce7; color: #15803d; font-size: 10px; font-weight: 900; padding: 3px 8px; border-radius: 6px; }
        .badge-susp { background: #fee2e2; color: #b91c1c; font-size: 10px; font-weight: 900; padding: 3px 8px; border-radius: 6px; }
        .code-pill { background: #e2e8f0; color: #334155; font-family: monospace; font-size: 11px; font-weight: 800; padding: 3px 7px; border-radius: 6px; }
        .btn-gear {
            width: 48px; background: #0f2b5c; color: #ffffff; border: none;
            font-size: 17px; cursor: pointer; display: flex; align-items: center; justify-content: center;
        }
        /* === MODO ESCRITORIO (PC / Pantallas anchas) === */
        @media (min-width: 960px) {
            body { padding: 24px 36px 50px 36px; }
            .container { max-width: 1320px; }
            .hero-header { padding: 22px 26px; border-radius: 20px; }
            .section-card { padding: 20px 24px; }
            .ruta-card { transition: transform 0.15s ease, box-shadow 0.15s ease; }
            .ruta-card:hover { transform: translateY(-2px); box-shadow: 0 6px 16px rgba(15, 43, 92, 0.08); }
            .ruta-title { font-size: 15.5px; }
            .ruta-sub { font-size: 12.5px; }
        }
    </style>
</head>
<body>

<!-- MENÚ LATERAL DESPLEGABLE (DRAWER GERENCIAL CON ICONOS SVG) -->
<div id="drawerOverlay" onclick="cerrarMenuDueno()" style="display:none; position:fixed; inset:0; background:rgba(15,23,42,0.65); backdrop-filter:blur(3px); z-index:9990;"></div>
<aside id="drawerDueno" style="position:fixed; top:0; bottom:0; left:-295px; width:275px; background:#0f172a; color:#f8fafc; z-index:9995; transition:left 0.25s ease; display:flex; flex-direction:column; box-shadow:6px 0 28px rgba(0,0,0,0.4);">
    <div style="flex-shrink:0; padding:18px; background:linear-gradient(135deg,#0f2b5c,#1e3a8a); border-bottom:1px solid rgba(255,255,255,0.1); display:flex; justify-content:space-between; align-items:center;">
        <div style="display:flex; align-items:center; gap:10px;">
            <div style="width:36px; height:36px; border-radius:10px; background:rgba(255,255,255,0.14); display:flex; align-items:center; justify-content:center;">
                <svg width="20" height="20" viewBox="0 0 32 32" fill="none">
                    <path d="M16 4L6 27H11.5L13.6 22H18.4L20.5 27H26L16 4ZM14.9 18L16 14.8L17.1 18H14.9Z" fill="#FFFFFF"/>
                    <path d="M8 17L24 9M24 9H18.5M24 9V14.5" stroke="#38BDF8" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>
            </div>
            <div>
                <div style="font-size:14px; font-weight:900; letter-spacing:0.3px;">AVANTA MASTER</div>
                <div style="font-size:10px; color:#93c5fd; font-weight:700;">Consola Ejecutiva</div>
            </div>
        </div>
        <button type="button" onclick="cerrarMenuDueno()" style="background:rgba(255,255,255,0.12); border:none; color:#fff; width:28px; height:28px; border-radius:8px; display:flex; align-items:center; justify-content:center; cursor:pointer;">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
        </button>
    </div>

    <div style="padding:12px 12px 36px 12px; display:flex; flex-direction:column; gap:6px; flex:1; min-height:0; overflow-y:auto;">
        <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase; padding:4px 10px; letter-spacing:0.5px;">Operación Multi-Ruta</div>

        <button type="button" onclick="cerrarMenuDueno()" style="width:100%; text-align:left; background:rgba(56,189,248,0.14); border:1px solid rgba(56,189,248,0.28); color:#38bdf8; padding:11px 13px; border-radius:12px; font-size:13px; font-weight:800; cursor:pointer; display:flex; align-items:center; gap:11px;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"></rect><rect x="14" y="3" width="7" height="7" rx="1"></rect><rect x="14" y="14" width="7" height="7" rx="1"></rect><rect x="3" y="14" width="7" height="7" rx="1"></rect></svg>
            Unidades y Rutas Activas
        </button>

        <button type="button" onclick="cerrarMenuDueno(); abrirVistaGerencial('mapa');" style="width:100%; text-align:left; background:transparent; border:1px solid transparent; color:#e2e8f0; padding:11px 13px; border-radius:12px; font-size:13px; font-weight:700; cursor:pointer; display:flex; align-items:center; gap:11px;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle></svg>
            Mapa en Vivo de Cobradores
        </button>

        <button type="button" onclick="cerrarMenuDueno(); abrirVistaGerencial('consolidado');" style="width:100%; text-align:left; background:transparent; border:1px solid transparent; color:#e2e8f0; padding:11px 13px; border-radius:12px; font-size:13px; font-weight:700; cursor:pointer; display:flex; align-items:center; gap:11px;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#4ade80" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"></line><line x1="12" y1="20" x2="12" y2="4"></line><line x1="6" y1="20" x2="6" y2="14"></line></svg>
            Consolidado Global
        </button>

        <a href="/seguridad" style="width:100%; text-align:left; background:rgba(239,68,68,0.14); border:1px solid rgba(248,113,113,0.32); color:#fecaca; padding:11px 12px; border-radius:12px; font-size:13px; font-weight:800; cursor:pointer; display:flex; align-items:center; gap:11px; text-decoration:none; box-sizing:border-box;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#f87171" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path></svg>
            Alertas de Seguridad
        </a>

        <a href="/oficina" style="width:100%; text-align:left; background:rgba(16,185,129,0.14); border:1px solid rgba(52,211,153,0.32); color:#a7f3d0; padding:11px 12px; border-radius:12px; font-size:13px; font-weight:800; cursor:pointer; display:flex; align-items:center; gap:11px; text-decoration:none; box-sizing:border-box;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#34d399" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="6" width="20" height="12" rx="2"></rect><circle cx="12" cy="12" r="2"></circle><path d="M6 12h.01M18 12h.01"></path></svg>
            Caja de Oficina (Bóveda)
        </a>

        <a href="/nomina" style="width:100%; text-align:left; background:rgba(139,92,246,0.14); border:1px solid rgba(167,139,250,0.32); color:#ddd6fe; padding:11px 12px; border-radius:12px; font-size:13px; font-weight:800; cursor:pointer; display:flex; align-items:center; gap:11px; text-decoration:none; box-sizing:border-box;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#a78bfa" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="9" cy="7" r="4"></circle><path d="M23 21v-2a4 4 0 0 0-3-3.87"></path><path d="M16 3.13a4 4 0 0 1 0 7.75"></path></svg>
            Nómina y Ahorros
        </a>

        {% if not session.get('es_subusuario') %}
        <a href="/subusuarios" style="width:100%; text-align:left; background:rgba(245,158,11,0.14); border:1px solid rgba(251,191,36,0.32); color:#fde68a; padding:11px 12px; border-radius:12px; font-size:13px; font-weight:800; cursor:pointer; display:flex; align-items:center; gap:11px; text-decoration:none; box-sizing:border-box;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#fbbf24" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="8.5" cy="7" r="4"></circle><polyline points="17 11 19 13 23 9"></polyline></svg>
            Equipo / Sub-usuarios
        </a>
        {% endif %}

        <div style="height:1px; background:rgba(255,255,255,0.08); margin:8px 6px;"></div>
        <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase; padding:4px 10px; letter-spacing:0.5px;">Administración</div>

        <button type="button" onclick="cerrarMenuDueno(); document.getElementById('modalNuevaRuta').style.display='flex';" style="width:100%; text-align:left; background:transparent; border:1px solid transparent; color:#e2e8f0; padding:11px 13px; border-radius:12px; font-size:13px; font-weight:700; cursor:pointer; display:flex; align-items:center; gap:11px;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#93c5fd" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="16"></line><line x1="8" y1="12" x2="16" y2="12"></line></svg>
            Crear Nueva Ruta
        </button>

        <a href="https://wa.me/593983860845?text=Hola%2C%20necesito%20soporte%20en%20Avanta%20Master" target="_blank" style="width:100%; text-align:left; background:transparent; border:1px solid transparent; color:#e2e8f0; padding:11px 13px; border-radius:12px; font-size:13px; font-weight:700; cursor:pointer; display:flex; align-items:center; gap:11px; text-decoration:none; box-sizing:border-box;">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#34d399" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>
            Soporte Técnico
        </a>

        <div style="margin-top:8px; padding-top:10px; border-top:1px solid rgba(255,255,255,0.08);">
            <a href="/logout" style="display:flex; align-items:center; gap:11px; padding:12px 14px; border-radius:12px; background:rgba(239,68,68,0.15); color:#fca5a5; text-decoration:none; font-size:13px; font-weight:800;">
                <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"></path><polyline points="16 17 21 12 16 7"></polyline><line x1="21" y1="12" x2="9" y2="12"></line></svg>
                Cerrar Sesión
            </a>
        </div>
    </div>
</aside>

<div class="container">
    <div class="hero-header">
        <div class="hero-top">
            <div class="brand-box">
                <button type="button" onclick="abrirMenuDueno()" title="Abrir Menú" style="width:42px; height:42px; border-radius:12px; background:rgba(255,255,255,0.16); border:1px solid rgba(255,255,255,0.28); color:#ffffff; cursor:pointer; display:flex; align-items:center; justify-content:center; flex-shrink:0;">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="3" y1="6" x2="21" y2="6"></line><line x1="3" y1="12" x2="21" y2="12"></line><line x1="3" y1="18" x2="21" y2="18"></line></svg>
                </button>
                <div class="logo-a">
                    <svg width="24" height="24" viewBox="0 0 32 32" fill="none">
                        <path d="M16 4L6 27H11.5L13.6 22H18.4L20.5 27H26L16 4ZM14.9 18L16 14.8L17.1 18H14.9Z" fill="#FFFFFF"/>
                        <path d="M8 17L24 9M24 9H18.5M24 9V14.5" stroke="#38BDF8" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
                    </svg>
                </div>
                <div>
                    <div style="font-weight:900; font-size:16px; letter-spacing:0.3px;">AVANTA MASTER</div>
                    <div style="font-size:11px; opacity:0.85;">Control Gerencial • Selección de Ruta</div>
                </div>
            </div>
            <div class="hero-actions">
                <button type="button" onclick="document.getElementById('modalNuevaRuta').style.display='flex'" class="btn-hero btn-new">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg>
                    Nueva Ruta
                </button>
            </div>
        </div>
        <div class="status-strip">
            <span style="color:#4ade80; display:inline-flex; align-items:center; gap:5px;">
                <svg width="9" height="9" viewBox="0 0 10 10"><circle cx="5" cy="5" r="5" fill="#4ade80"/></svg>
                Nube Sincronizada
            </span>
            <span>{{ fecha_banner }}</span>
        </div>
    </div>

    {% if aviso_vence %}
    <div style="background:#fffbeb; border:1.5px solid #f59e0b; border-left:5px solid #d97706; border-radius:14px; padding:12px 14px; margin-bottom:12px; display:flex; align-items:center; justify-content:space-between; gap:10px; box-shadow:0 4px 12px rgba(217,119,6,0.12);">
        <div>
            <div style="font-size:12.5px; font-weight:900; color:#92400e;">
                {% if aviso_vence.dias == 0 %}
                    ⚠ Tu licencia vence HOY ({{ aviso_vence.fecha }})
                {% elif aviso_vence.dias == 1 %}
                    ⚠ Tu licencia vence MAÑANA ({{ aviso_vence.fecha }})
                {% else %}
                    ⚠ Tu licencia vence en {{ aviso_vence.dias }} días ({{ aviso_vence.fecha }})
                {% endif %}
            </div>
            <div style="font-size:11px; color:#b45309; font-weight:600; margin-top:2px;">
                Renueva a tiempo para evitar interrupciones en tus rutas.
            </div>
        </div>
        <a href="https://wa.me/593983860845?text=Hola%2C%20deseo%20renovar%20la%20licencia%20de%20{{ aviso_vence.empresa|urlencode }}" target="_blank"
           style="background:#16a34a; color:#ffffff; text-decoration:none; padding:8px 12px; border-radius:9px; font-size:11.5px; font-weight:800; white-space:nowrap; flex-shrink:0;">
            Renovar
        </a>
    </div>
    {% endif %}

    <input type="text" id="buscadorRutas" onkeyup="filtrarRutas()" class="search-box" placeholder="Buscar ruta, cobrador o código...">
    {% if request.args.get('ok') %}
    <div id="alertaRutaOk" style="background:#dcfce7; color:#15803d; border:1px solid #86efac; padding:11px 14px; border-radius:12px; font-size:12.5px; font-weight:800; margin-bottom:12px; display:flex; align-items:center; justify-content:space-between;">
        <span>✓ {{ 'Nueva ruta creada y lista para operar.' if request.args.get('ok') == 'creada' else 'Cambios guardados y credenciales actualizadas.' }}</span>
        <span onclick="this.parentElement.remove()" style="cursor:pointer; font-size:15px;">×</span>
    </div>
    {% elif request.args.get('err') %}
    <div style="background:#fef2f2; color:#dc2626; border:1px solid #fecaca; padding:11px 14px; border-radius:12px; font-size:12.5px; font-weight:800; margin-bottom:12px;">
        ⚠ {{ 'Has alcanzado el límite máximo de rutas de tu plan. Contacta a soporte para ampliarlo.' if request.args.get('err') == 'limite' else ('La clave debe tener al menos 4 caracteres.' if request.args.get('err') == 'clave' else ('Ese usuario cobrador ya está en uso en otra ruta.' if request.args.get('err') == 'duplicado' else 'Verifica los datos ingresados.')) }}
    </div>
    {% endif %}

    <div class="section-card">
        <div class="section-head">
            <h3>Unidades y Rutas Activas</h3>
            <span class="count-pill">{{ rutas|length }} Ruta(s)</span>
        </div>

        {% for r in rutas %}
        <div class="ruta-card item-ruta" data-nombre="{{ (r['nombre'] ~ ' ' ~ (r['usuario_cobrador'] or '') ~ ' ' ~ r['codigo_app'])|lower }}"
             style="border-left: 4px solid {{ '#16a34a' if r['estado'] == 'Activa' else '#dc2626' }};">
            <a href="/panel-ruta/{{ r['id'] }}" class="ruta-link">
                <div>
                    <div class="ruta-title">{{ r['nombre'] }}</div>
                    <div class="ruta-sub">Cobrador: {{ r['usuario_cobrador'] or 'Sin asignar' }} • GPS: {{ 'Activo' if r['gps_habilitado'] else 'Off' }}{% if r.get('ultima_ubicacion') %} • Últ. act: {{ r['ultima_ubicacion'] }}{% endif %}</div>
                </div>
                <div style="text-align:right; display:flex; flex-direction:column; align-items:flex-end; gap:4px;">
                    <span class="{{ 'badge-activa' if r['estado'] == 'Activa' else 'badge-susp' }}">{{ r['estado']|upper }}</span>
                    <span class="code-pill">{{ r['codigo_app'] }}</span>
                </div>
            </a>
            <button type="button" class="btn-gear" onclick='abrirConfigRuta({{ r|tojson }})' title="Configurar Ruta">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"></path></svg>
            </button>
        </div>
        {% endfor %}
    </div>
</div>

<!-- MODAL CONSOLIDADO GLOBAL Y MAPA GPS -->
<div id="modalConsolidadoGlobal" onclick="this.style.display='none'" style="display:none; position:fixed; inset:0; background:rgba(15,23,42,0.78); backdrop-filter:blur(4px); z-index:9999; align-items:center; justify-content:center; padding:12px;">
    <div onclick="event.stopPropagation()" style="background:#f8fafc; width:100%; max-width:600px; max-height:92vh; overflow-y:auto; border-radius:20px; box-shadow:0 24px 48px rgba(0,0,0,0.35); border:1px solid #cbd5e1;">
        <div style="background:linear-gradient(135deg,#0f2b5c,#1e3a8a); color:#ffffff; padding:16px 18px; display:flex; justify-content:space-between; align-items:center; position:sticky; top:0; z-index:10;">
            <div>
                <div id="tituloVistaGerencial" style="font-size:15px; font-weight:900; letter-spacing:0.2px;">CONSOLIDADO GLOBAL MULTI-RUTA</div>
                <div style="font-size:11px; opacity:0.85;">Monitoreo en tiempo real de todas las rutas</div>
            </div>
            <div style="display:flex; gap:8px; align-items:center;">
                <button type="button" onclick="cargarConsolidadoGlobal()" style="background:rgba(255,255,255,0.18); border:1px solid rgba(255,255,255,0.3); color:#fff; padding:6px 10px; border-radius:8px; font-size:11px; font-weight:700; cursor:pointer; display:inline-flex; align-items:center; gap:5px;">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg>
                    Actualizar
                </button>
                <button type="button" onclick="document.getElementById('modalConsolidadoGlobal').style.display='none'" style="background:rgba(255,255,255,0.15); border:none; color:#fff; width:30px; height:30px; border-radius:8px; display:flex; align-items:center; justify-content:center; cursor:pointer;">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
                </button>
            </div>
        </div>

        <div style="padding:14px;">
            <div id="bloqueTarjetasGlobales" style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:12px;">
                <div style="background:#ffffff; padding:12px; border-radius:14px; border:1px solid #e2e8f0;">
                    <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase;">Cartera Total en Calle</div>
                    <div id="globCartera" style="font-size:18px; font-weight:900; color:#0f2b5c; margin-top:3px;">$0.00</div>
                </div>
                <div style="background:#ffffff; padding:12px; border-radius:14px; border:1px solid #e2e8f0;">
                    <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase;">Caja Líquida Global</div>
                    <div id="globCaja" style="font-size:18px; font-weight:900; color:#16a34a; margin-top:3px;">$0.00</div>
                </div>
                <div style="background:#ffffff; padding:12px; border-radius:14px; border:1px solid #e2e8f0;">
                    <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase;">Recaudo Hoy (Todas)</div>
                    <div id="globRecaudo" style="font-size:17px; font-weight:900; color:#0284c7; margin-top:3px;">$0.00</div>
                </div>
                <div style="background:#ffffff; padding:12px; border-radius:14px; border:1px solid #e2e8f0;">
                    <div style="font-size:10px; font-weight:800; color:#64748b; text-transform:uppercase;">Patrimonio Consolidado</div>
                    <div id="globPatrimonio" style="font-size:17px; font-weight:900; color:#7c3aed; margin-top:3px;">$0.00</div>
                </div>
            </div>

            <div id="bloqueMapaGps" style="background:#ffffff; border-radius:14px; border:1px solid #e2e8f0; padding:10px; margin-bottom:12px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                    <span style="font-size:12px; font-weight:800; color:#0f172a; display:inline-flex; align-items:center; gap:6px;">
                        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#0284c7" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle></svg>
                        Ubicación GPS en Vivo de Cobradores
                    </span>
                    <span id="globGpsCount" style="font-size:10.5px; font-weight:700; color:#0284c7; background:#e0f2fe; padding:2px 8px; border-radius:99px;">0 en línea</span>
                </div>
                <div id="mapaCobradoresLive" style="width:100%; height:290px; border-radius:10px; background:#e2e8f0; z-index:1;"></div>
            </div>

            <div id="bloqueDesgloseRutas" style="background:#ffffff; border-radius:14px; border:1px solid #e2e8f0; padding:12px;">
                <div style="font-size:12px; font-weight:800; color:#0f172a; margin-bottom:8px; display:inline-flex; align-items:center; gap:6px;">
                    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#0f2b5c" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"></line><line x1="12" y1="20" x2="12" y2="4"></line><line x1="6" y1="20" x2="6" y2="14"></line></svg>
                    Desglose por Unidad / Ruta
                </div>
                <div id="globTablaRutas" style="display:flex; flex-direction:column; gap:8px;"></div>
            </div>
        </div>
    </div>
</div>

<!-- MODAL NUEVA RUTA -->
<div id="modalNuevaRuta" onclick="this.style.display='none'" style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(15,23,42,0.75); z-index:999; align-items:center; justify-content:center; padding:16px;">
    <form method="POST" action="/api/rutas/crear" onclick="event.stopPropagation()" style="background:#fff; width:100%; max-width:370px; border-radius:16px; overflow:hidden; box-shadow:0 20px 40px rgba(0,0,0,0.3);">
        <div style="background:#0f2b5c; color:#fff; padding:14px 16px; font-weight:900;">Crear Nueva Ruta</div>
        <div style="padding:16px;">
            <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Nombre de la Ruta / Cobrador</label>
            <input type="text" name="nombre" required placeholder="Ej. RUTA 2 - NORTE" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; margin-bottom:10px;">
            <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Usuario Cobrador</label>
            <input type="text" name="usuario_cobrador" required placeholder="Ej. cobrador2" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; margin-bottom:10px;">
            <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Clave de Acceso Cobrador</label>
            <input type="text" name="clave_cobrador" required placeholder="Mínimo 4 caracteres" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; margin-bottom:14px;">
            <div style="display:flex; gap:8px;">
                <button type="button" onclick="document.getElementById('modalNuevaRuta').style.display='none'" style="flex:1; padding:11px; background:#e2e8f0; border:none; border-radius:10px; font-weight:800; color:#334155;">Cancelar</button>
                <button type="submit" style="flex:1.4; padding:11px; background:#16a34a; color:#fff; border:none; border-radius:10px; font-weight:800;">Crear Ruta</button>
            </div>
        </div>
    </form>
</div>

<!-- MODAL CONFIGURACIÓN DE RUTA -->
<div id="modalConfigRuta" onclick="this.style.display='none'" style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(15,23,42,0.75); z-index:999; align-items:center; justify-content:center; padding:16px;">
    <form method="POST" action="/api/rutas/actualizar" onclick="event.stopPropagation()" style="background:#fff; width:100%; max-width:440px; max-height:90vh; display:flex; flex-direction:column; border-radius:16px; overflow:hidden; box-shadow:0 20px 40px rgba(0,0,0,0.3);">
        <div style="flex-shrink:0; background:#0f2b5c; color:#fff; padding:14px 16px; font-weight:900; display:flex; justify-content:space-between; align-items:center;">
            <span>Configuración de Unidad</span>
            <span id="cfgCodigoApp" style="font-family:monospace; background:rgba(255,255,255,0.2); padding:2px 8px; border-radius:6px; font-size:12px;"></span>
        </div>
        <div style="padding:16px; overflow-y:auto; flex:1; min-height:0;">
            <input type="hidden" name="ruta_id" id="cfgRutaId">
            <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Nombre de la Ruta</label>
            <input type="text" name="nombre" id="cfgNombre" required style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; margin-bottom:10px;">
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:10px;">
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Usuario Cobrador</label>
                    <input type="text" name="usuario_cobrador" id="cfgUsuario" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px;">
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Clave Cobrador</label>
                    <input type="text" name="clave_cobrador" id="cfgClave" placeholder="Mínimo 4 caracteres (opcional)" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px;">
                </div>
            </div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:14px;">
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Estado de Ruta</label>
                    <select name="estado" id="cfgEstado" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="Activa">Activa</option>
                        <option value="Suspendida">Suspendida</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Rastreo GPS</label>
                    <select name="gps_habilitado" id="cfgGps" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Sí (Activo)</option>
                        <option value="0">No (Apagado)</option>
                    </select>
                </div>
            </div>
            <div style="margin-bottom:14px;">
                <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Tope Máximo por Crédito ($ • 0 = Sin límite)</label>
                <input type="number" step="0.01" min="0" name="tope_credito" id="cfgTope" placeholder="0.00" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:700;">
            </div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:10px;">
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Crear Créditos</label>
                    <select name="puede_crear_creditos" id="cfgPuedeCred" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Renovar Créditos</label>
                    <select name="puede_renovar_creditos" id="cfgPuedeRenov" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Registrar Gastos</label>
                    <select name="puede_registrar_gastos" id="cfgPuedeGast" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Revertir / Editar Pagos</label>
                    <select name="puede_revertir_pagos" id="cfgPuedeRev" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Enrutar Manual</label>
                    <select name="puede_enrutar_manual" id="cfgPuedeEnr" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
                <div>
                    <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Cerrar Caja</label>
                    <select name="puede_cerrar_caja" id="cfgPuedeCierre" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:800;">
                        <option value="1">Permitido</option>
                        <option value="0">Bloqueado</option>
                    </select>
                </div>
            </div>
            <div style="margin-bottom:14px;">
                <label style="font-size:11px; font-weight:800; color:#475569; display:block; margin-bottom:4px;">Tope Gasto Diario ({{ moneda }} • 0 = Sin límite)</label>
                <input type="number" step="0.01" min="0" name="tope_gasto_diario" id="cfgTopeGasto" placeholder="0.00" style="width:100%; padding:10px; border:1.5px solid #cbd5e1; border-radius:10px; font-weight:700;">
            </div>

            <div style="display:flex; gap:8px;">
                <button type="button" onclick="document.getElementById('modalConfigRuta').style.display='none'" style="flex:1; padding:11px; background:#e2e8f0; border:none; border-radius:10px; font-weight:800; color:#334155; cursor:pointer;">Cancelar</button>
                <button type="submit" style="flex:1.4; padding:11px; background:#0f2b5c; color:#fff; border:none; border-radius:10px; font-weight:800; cursor:pointer;">Guardar Cambios</button>
            </div>
        </div>
    </form>
</div>

<script>
let mapaGlobalObj = null;
let capaMarcadoresGps = null;

function abrirMenuDueno() {
    document.getElementById('drawerOverlay').style.display = 'block';
    document.getElementById('drawerDueno').style.left = '0';
}
function cerrarMenuDueno() {
    document.getElementById('drawerOverlay').style.display = 'none';
    document.getElementById('drawerDueno').style.left = '-295px';
}
function filtrarRutas() {
    const q = document.getElementById('buscadorRutas').value.toLowerCase().trim();
    document.querySelectorAll('.item-ruta').forEach(el => {
        el.style.display = el.getAttribute('data-nombre').includes(q) ? 'flex' : 'none';
    });
}

function abrirConfigRuta(r) {
    document.getElementById('cfgRutaId').value = r.id;
    document.getElementById('cfgCodigoApp').innerText = r.codigo_app || '';
    document.getElementById('cfgNombre').value = r.nombre || '';
    document.getElementById('cfgUsuario').value = r.usuario_cobrador || '';
    document.getElementById('cfgClave').value = r.clave_visible || '';
    document.getElementById('cfgEstado').value = r.estado || 'Activa';
    document.getElementById('cfgGps').value = String(r.gps_habilitado ?? 1);
    document.getElementById('modalConfigRuta').style.display = 'flex';
    document.getElementById('cfgTope').value = r.tope_credito || 0;
    document.getElementById('cfgPuedeCred').value = String(r.puede_crear_creditos ?? 1);
    document.getElementById('cfgPuedeRenov').value = String(r.puede_renovar_creditos ?? 1);
    document.getElementById('cfgPuedeGast').value = String(r.puede_registrar_gastos ?? 1);
    document.getElementById('cfgPuedeRev').value = String(r.puede_revertir_pagos ?? 1);
    document.getElementById('cfgPuedeEnr').value = String(r.puede_enrutar_manual ?? 1);
    document.getElementById('cfgPuedeCierre').value = String(r.puede_cerrar_caja ?? 1);
    document.getElementById('cfgTopeGasto').value = r.tope_gasto_diario || 0;
}

function enfocarMapaRuta(lat, lng, nombre) {
    const contMapa = document.getElementById('mapaCobradoresLive');
    const d = 0.008;
    const minLon = (parseFloat(lng) - d).toFixed(6);
    const minLat = (parseFloat(lat) - d).toFixed(6);
    const maxLon = (parseFloat(lng) + d).toFixed(6);
    const maxLat = (parseFloat(lat) + d).toFixed(6);
    const urlOsm = 'https://www.' + 'openstreetmap.org/export/embed.html?bbox=' + minLon + ',' + minLat + ',' + maxLon + ',' + maxLat + '&layer=mapnik&marker=' + lat + ',' + lng;
    contMapa.innerHTML = `<iframe width="100%" height="100%" frameborder="0" style="border:0; border-radius:10px;" src="${urlOsm}"></iframe>`;
}

function abrirVistaGerencial(modo) {
    document.getElementById('modalConsolidadoGlobal').style.display = 'flex';
    const bTarj = document.getElementById('bloqueTarjetasGlobales');
    const bMapa = document.getElementById('bloqueMapaGps');
    const bDesg = document.getElementById('bloqueDesgloseRutas');
    const tit = document.getElementById('tituloVistaGerencial');

    if (modo === 'mapa') {
        tit.innerText = 'MAPA EN VIVO DE COBRADORES';
        bTarj.style.display = 'none';
        bMapa.style.display = 'block';
        bDesg.style.display = 'block';
    } else {
        tit.innerText = 'CONSOLIDADO GLOBAL MULTI-RUTA';
        bTarj.style.display = 'grid';
        bMapa.style.display = 'none';
        bDesg.style.display = 'block';
    }
    cargarConsolidadoGlobal();
}

function cargarConsolidadoGlobal() {
    const cont = document.getElementById('globTablaRutas');
    cont.innerHTML = '<div style="font-size:12px; color:#64748b; text-align:center; padding:10px;">Sincronizando rutas en tiempo real...</div>';

    fetch('/api/consolidado-global')
        .then(r => r.json())
        .then(data => {
            if (data.status !== 'ok') {
                cont.innerHTML = `<div style="color:#dc2626; font-size:12px;">Error: ${data.message || 'No se pudo cargar'}</div>`;
                return;
            }
            const t = data.totales;
            document.getElementById('globCartera').innerText = '$' + Number(t.cartera_calle).toFixed(2);
            document.getElementById('globCaja').innerText = '$' + Number(t.caja_liquida).toFixed(2);
            document.getElementById('globRecaudo').innerText = '$' + Number(t.recaudo_hoy).toFixed(2);
            document.getElementById('globPatrimonio').innerText = '$' + Number(t.patrimonio_total).toFixed(2);

            let gpsActivos = 0;
            let primerGps = null;
            cont.innerHTML = '';

            data.rutas.forEach(r => {
                const lat = parseFloat(r.latitud);
                const lng = parseFloat(r.longitud);
                const tieneGps = !isNaN(lat) && !isNaN(lng) && r.gps_habilitado === 1;
                if (tieneGps) {
                    gpsActivos++;
                    if (!primerGps) primerGps = { lat, lng, nombre: r.nombre };
                }
                const btnMapa = tieneGps
                    ? `<div style="display:flex; gap:6px; margin-top:8px;">
                        <button type="button" onclick="enfocarMapaRuta(${lat}, ${lng}, '${r.nombre}')" style="flex:1; padding:7px; background:#0284c7; color:#fff; border:none; border-radius:8px; font-size:11px; font-weight:700; cursor:pointer;">Ver en Mapa</button>
                        <a href="${'https://www.google.com' + '/maps?q=' + lat + ',' + lng}" target="_blank" style="flex:1; text-align:center; padding:7px; background:#e0f2fe; color:#0369a1; border-radius:8px; font-size:11px; font-weight:700; text-decoration:none;">Abrir Google Maps</a>
                       </div>`
                    : '';

                cont.innerHTML += `
                    <div style="background:#f8fafc; border:1px solid #e2e8f0; border-left:4px solid ${r.estado === 'Activa' ? '#16a34a' : '#dc2626'}; border-radius:10px; padding:10px;">
                        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
                            <span style="font-size:13px; font-weight:800; color:#0f2b5c;">${r.nombre} (${r.cobrador || 'Sin asignar'})</span>
                            <span style="font-size:10px; font-weight:700; color:${tieneGps ? '#0284c7' : '#64748b'};">${tieneGps ? 'GPS: ' + (r.ultima_ubicacion || 'Activo') : 'Sin señal GPS'}</span>
                        </div>
                        <div style="display:grid; grid-template-columns:repeat(3,1fr); gap:6px; font-size:11px; color:#334155;">
                            <div>Calle: <b>$${Number(r.cartera_calle).toFixed(2)}</b></div>
                            <div>Caja: <b style="color:#16a34a;">$${Number(r.caja_liquida).toFixed(2)}</b></div>
                            <div>Hoy: <b style="color:#0284c7;">$${Number(r.recaudo_hoy).toFixed(2)}</b></div>
                        </div>
                        ${btnMapa}
                    </div>
                `;
            });

            document.getElementById('globGpsCount').innerText = gpsActivos + ' en línea';
            const contMapa = document.getElementById('mapaCobradoresLive');
            if (primerGps) {
                enfocarMapaRuta(primerGps.lat, primerGps.lng, primerGps.nombre);
            } else if (navigator.geolocation) {
                navigator.geolocation.getCurrentPosition(
                    function(pos) {
                        enfocarMapaRuta(pos.coords.latitude.toFixed(6), pos.coords.longitude.toFixed(6), 'Ubicación Actual');
                    },
                    function() {
                        const urlWorld = 'https://www.' + 'openstreetmap.org/export/embed.html?bbox=-180,-65,180,75&layer=mapnik';
                        contMapa.innerHTML = `<iframe width="100%" height="100%" frameborder="0" style="border:0; border-radius:10px;" src="${urlWorld}"></iframe>`;
                    },
                    { timeout: 8000 }
                );
            } else {
                const urlWorld = 'https://www.' + 'openstreetmap.org/export/embed.html?bbox=-180,-65,180,75&layer=mapnik';
                contMapa.innerHTML = `<iframe width="100%" height="100%" frameborder="0" style="border:0; border-radius:10px;" src="${urlWorld}"></iframe>`;
            }
        })
        .catch(err => {
            cont.innerHTML = `<div style="color:#dc2626; font-size:12px;">Error de red: ${err}</div>`;
        });
}

</script>
</body>
</html>
"""


# ==========================================
# RUTAS LÓGICAS COMPARTIDAS CON NEON
# ==========================================
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u_in = (request.form.get("usuario") or "").strip()
        p_in = (request.form.get("clave") or "").strip()
        conn = get_db()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, nombre, estado, clave_dueno, COALESCE(fecha_vencimiento, '') AS fecha_vencimiento FROM empresas WHERE LOWER(usuario_dueno) = LOWER(%s) LIMIT 1", (u_in,))
            emp = cursor.fetchone()
            sub = None
            if not emp:
                cursor.execute("""
                    SELECT s.id, s.empresa_id, s.nombre, s.clave, s.rol, s.estado,
                           e.nombre AS emp_nombre, e.estado AS emp_estado, COALESCE(e.fecha_vencimiento, '') AS emp_vence
                    FROM subusuarios s
                    JOIN empresas e ON s.empresa_id = e.id
                    WHERE LOWER(s.usuario) = LOWER(%s) LIMIT 1
                """, (u_in,))
                sub = cursor.fetchone()

        if emp and _verify_password(emp["clave_dueno"], p_in):
            emp_d = dict(emp)
            if str(emp_d.get("estado") or "").strip().lower() != "activa":
                return render_template_string(LOGIN_HTML, error="Empresa suspendida. Contacte al administrador del sistema.")
            if _licencia_vencida(emp_d.get("fecha_vencimiento")):
                return render_template_string(LOGIN_HTML, error="Licencia vencida. Contacta a soporte para renovar tu servicio.")
            if not _password_is_hashed(emp_d.get("clave_dueno")):
                with conn.cursor() as cursor:
                    cursor.execute("UPDATE empresas SET clave_dueno = %s WHERE id = %s", (generate_password_hash(p_in), emp_d["id"]))
                conn.commit()
            session.clear()
            session.permanent = True
            tz_detectada = (request.form.get("tz_cliente") or "UTC").strip()
            simbolo_mon, codigo_mon = detectar_moneda_por_tz(tz_detectada)
            session["tz"] = tz_detectada
            session["moneda_simbolo"] = simbolo_mon
            session["moneda_codigo"] = codigo_mon
            session["dueno_autenticado"] = True
            session["super_admin"] = (int(emp_d["id"]) == 1)
            session["empresa_id"] = int(emp_d["id"])
            session["empresa_nombre"] = emp_d["nombre"]
            session["es_subusuario"] = False
            session["rol_usuario"] = "Dueño"
            return redirect("/")

        if sub and _verify_password(sub["clave"], p_in):
            sub_d = dict(sub)
            if str(sub_d.get("emp_estado") or "").strip().lower() != "activa":
                return render_template_string(LOGIN_HTML, error="Empresa suspendida. Contacte al administrador del sistema.")
            if _licencia_vencida(sub_d.get("emp_vence")):
                return render_template_string(LOGIN_HTML, error="Licencia de la empresa vencida. Contacta al administrador.")
            if str(sub_d.get("estado") or "").strip().lower() != "activa":
                return render_template_string(LOGIN_HTML, error="Tu acceso de usuario está suspendido. Consulta con el Dueño.")
            session.clear()
            session.permanent = True
            tz_detectada = (request.form.get("tz_cliente") or "UTC").strip()
            simbolo_mon, codigo_mon = detectar_moneda_por_tz(tz_detectada)
            session["tz"] = tz_detectada
            session["moneda_simbolo"] = simbolo_mon
            session["moneda_codigo"] = codigo_mon
            session["dueno_autenticado"] = True
            session["super_admin"] = False
            session["empresa_id"] = int(sub_d["empresa_id"])
            session["empresa_nombre"] = sub_d["emp_nombre"]
            session["es_subusuario"] = True
            session["subusuario_id"] = int(sub_d["id"])
            session["rol_usuario"] = sub_d.get("rol") or "Secretaria"
            session["nombre_usuario"] = sub_d.get("nombre") or u_in
            return redirect("/")

        return render_template_string(LOGIN_HTML, error="Credenciales gerenciales incorrectas.")
    return render_template_string(LOGIN_HTML, error=None)

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@app.route("/rutas")
@dueno_required
def listado_rutas():
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    aviso_vence = None
    with conn.cursor() as cursor:
        cursor.execute("SELECT * FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC", (emp_id,))
        rutas = [dict(r) for r in cursor.fetchall()]
        for ruta in rutas:
            ruta["tiene_clave"] = bool(ruta.get("clave_cobrador"))
            ruta["clave_cobrador"] = ""  # Nunca enviar hashes de contraseñas al navegador.

        cursor.execute("SELECT nombre, COALESCE(fecha_vencimiento, '') AS fecha_vencimiento FROM empresas WHERE id = %s", (emp_id,))
        emp_row = cursor.fetchone()
        if emp_row:
            fv = str(emp_row["fecha_vencimiento"] or "").strip()[:10]
            if len(fv) == 10:
                try:
                    dias = (date.fromisoformat(fv) - date.today()).days
                    if 0 <= dias <= 5:
                        aviso_vence = {
                            "dias": dias,
                            "fecha": fv,
                            "empresa": emp_row["nombre"] or "mi empresa"
                        }
                except ValueError:
                    pass

    ahora_ec = datetime.utcnow() - timedelta(hours=5)
    meses = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre")
    fecha_banner = f"{ahora_ec.day} de {meses[ahora_ec.month - 1]} de {ahora_ec.year}"
    return render_template_string(HTML_RUTAS, rutas=rutas, fecha_banner=fecha_banner, aviso_vence=aviso_vence)

@app.route("/panel-ruta/<int:ruta_id>")
@dueno_required
def seleccionar_panel_ruta(ruta_id):
    emp_id = int(session.get("empresa_id") or 0)
    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (ruta_id, emp_id))
        if not cursor.fetchone():
            return jsonify({"status": "error", "message": "La ruta no pertenece a esta empresa."}), 404
    session["ruta_activa_id"] = ruta_id
    return redirect("/?ruta=1")

@app.route("/api/rutas/crear", methods=["POST"])
@dueno_required
def api_crear_ruta():
    import uuid
    emp_id = int(session.get("empresa_id") or 1)
    nombre = str(request.form.get("nombre") or "").strip().upper()
    usuario = str(request.form.get("usuario_cobrador") or "").strip()
    clave = str(request.form.get("clave_cobrador") or "").strip()
    if nombre and usuario and len(clave) >= 4:
        conn = get_db()
        with conn.cursor() as cursor:
            cursor.execute("SELECT COALESCE(limite_rutas, 3) AS lim FROM empresas WHERE id = %s", (emp_id,))
            row_lim = cursor.fetchone()
            limite_rutas = int(row_lim["lim"]) if row_lim else 3

            cursor.execute("SELECT COUNT(*) AS tot FROM rutas WHERE COALESCE(empresa_id, 1) = %s", (emp_id,))
            rutas_actuales = int(cursor.fetchone()["tot"])
            if rutas_actuales >= limite_rutas:
                return redirect("/rutas?err=limite")

            cursor.execute("SELECT 1 FROM rutas WHERE LOWER(usuario_cobrador) = LOWER(%s) LIMIT 1", (usuario,))
            if cursor.fetchone():
                return redirect("/rutas?err=duplicado")

            cod = uuid.uuid4().hex[:10]
            f_hoy = ahora_local().strftime("%Y-%m-%d %H:%M")
            cursor.execute("""
                INSERT INTO rutas (nombre, codigo_app, usuario_cobrador, clave_cobrador, clave_visible, estado, gps_habilitado, fecha_creacion, empresa_id)
                VALUES (%s, %s, %s, %s, %s, 'Activa', 1, %s, %s)
            """, (nombre, cod, usuario, generate_password_hash(clave), clave, f_hoy, emp_id))
        conn.commit()
        return redirect("/rutas?ok=creada")
    return redirect("/rutas?err=datos")

@app.route("/api/rutas/actualizar", methods=["POST"])
@dueno_required
def api_actualizar_ruta():
    def _leer_permiso(campo, default=1):
        val = request.form.get(campo)
        return int(val) if val in ("0", "1") else default

    rid = int(request.form.get("ruta_id") or 0)
    nombre = str(request.form.get("nombre") or "").strip().upper()
    usuario = str(request.form.get("usuario_cobrador") or "").strip()
    clave = str(request.form.get("clave_cobrador") or "").strip()
    estado = str(request.form.get("estado") or "Activa").strip()
    gps_hab = int(request.form.get("gps_habilitado") or 0)
    tope_cred = float(request.form.get("tope_credito") or 0)
    puede_cred = _leer_permiso("puede_crear_creditos", 1)
    puede_renov = _leer_permiso("puede_renovar_creditos", 1)
    puede_gast = _leer_permiso("puede_registrar_gastos", 1)
    puede_rev = _leer_permiso("puede_revertir_pagos", 1)
    puede_enr = _leer_permiso("puede_enrutar_manual", 1)
    puede_cierre = _leer_permiso("puede_cerrar_caja", 1)
    tope_gast = float(request.form.get("tope_gasto_diario") or 0)

    if rid and nombre:
        if clave and len(clave) < 4:
            return redirect("/rutas?err=clave")
        emp_id = int(session.get("empresa_id") or 0)
        conn = get_db()
        with conn.cursor() as cursor:
            if usuario:
                cursor.execute("SELECT 1 FROM rutas WHERE LOWER(usuario_cobrador) = LOWER(%s) AND id <> %s LIMIT 1", (usuario, rid))
                if cursor.fetchone():
                    return redirect("/rutas?err=duplicado")
            if clave:
                cursor.execute("""
                    UPDATE rutas
                    SET nombre = %s, usuario_cobrador = %s, clave_cobrador = %s, clave_visible = %s, estado = %s,
                        gps_habilitado = %s, tope_credito = %s, puede_crear_creditos = %s,
                        puede_renovar_creditos = %s, puede_registrar_gastos = %s,
                        puede_revertir_pagos = %s, puede_enrutar_manual = %s,
                        puede_cerrar_caja = %s, tope_gasto_diario = %s
                    WHERE id = %s AND COALESCE(empresa_id, 1) = %s
                """, (
                    nombre, usuario, generate_password_hash(clave), clave, estado,
                    gps_hab, tope_cred, puede_cred, puede_renov, puede_gast,
                    puede_rev, puede_enr, puede_cierre, tope_gast, rid, emp_id
                ))
            else:
                cursor.execute("""
                    UPDATE rutas
                    SET nombre = %s, usuario_cobrador = %s, estado = %s, gps_habilitado = %s,
                        tope_credito = %s, puede_crear_creditos = %s, puede_renovar_creditos = %s,
                        puede_registrar_gastos = %s, puede_revertir_pagos = %s,
                        puede_enrutar_manual = %s, puede_cerrar_caja = %s, tope_gasto_diario = %s
                    WHERE id = %s AND COALESCE(empresa_id, 1) = %s
                """, (
                    nombre, usuario, estado, gps_hab, tope_cred, puede_cred, puede_renov,
                    puede_gast, puede_rev, puede_enr, puede_cierre, tope_gast, rid, emp_id
                ))
        conn.commit()
        return redirect("/rutas?ok=actualizada")
    return redirect("/rutas?err=datos")

@app.route("/api/exportar_excel")
@dueno_required
def api_exportar_excel():
    import csv, io
    from flask import Response
    emp_id = int(session.get("empresa_id") or 1)
    rid = int(session.get("ruta_activa_id") or 1)
    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("""
            SELECT c.*,
                   COALESCE((SELECT SUM(p.valor_pagado) FROM pagos p WHERE p.cliente_id = c.id), 0) AS total_pagado
            FROM clientes c
            WHERE c.ruta_id = %s AND COALESCE(c.empresa_id, 1) = %s
            ORDER BY COALESCE(c.orden, c.id) ASC, c.id ASC
        """, (rid, emp_id))
        filas = cursor.fetchall()
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["ID", "Cliente", "Cedula", "Telefono", "Direccion", "Frecuencia", "Capital Prestado", "Interes %", "Total a Pagar", "Pagado", "Saldo Pendiente", "Cuotas", "Valor Cuota", "Estado", "Fecha Credito"])
    for r in filas:
        d = dict(r)
        cap = float(d.get("monto") or d.get("capital_prestado") or d.get("monto_prestado") or 0)
        inte = d.get("interes_porcentaje") or d.get("interes") or 0
        tot = float(d.get("monto_total") or 0)
        pag = float(d.get("total_pagado") or 0)
        sal = max(0.0, round(tot - pag, 2))
        cuotas = d.get("cuotas") or d.get("cuotas_totales") or 0
        fecha_cred = str(d.get("fecha_inicio") or d.get("fecha_credito") or "").strip()[:10]
        writer.writerow([
            d.get("id"), d.get("nombre"), d.get("identificacion"), d.get("telefono"), d.get("direccion"),
            d.get("frecuencia"), f"{cap:.2f}", inte,
            f"{tot:.2f}", f"{pag:.2f}", f"{sal:.2f}", cuotas,
            f"{float(d.get('valor_cuota') or 0):.2f}", d.get("estado"), fecha_cred
        ])
    fecha_arch = ahora_local().strftime("%Y-%m-%d")
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=Avanta_Cartera_Ruta{rid}_{fecha_arch}.csv"}
    )

@app.route("/api/exportar_pdf")
@dueno_required
def api_exportar_pdf():
    emp_id = int(session.get("empresa_id") or 1)
    rid = int(session.get("ruta_activa_id") or 1)
    moneda = session.get("moneda_simbolo") or "$"
    fecha_hoy = ahora_local().strftime("%d/%m/%Y %H:%M")

    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("SELECT nombre, usuario_cobrador FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (rid, emp_id))
        r_info = cursor.fetchone()
        nombre_ruta = r_info["nombre"] if r_info else f"Ruta {rid}"
        cobrador = (r_info["usuario_cobrador"] or "Sin asignar") if r_info else "Sin asignar"

        cursor.execute("""
            SELECT c.*,
                   COALESCE((SELECT SUM(p.valor_pagado) FROM pagos p WHERE p.cliente_id = c.id), 0) AS total_pagado
            FROM clientes c
            WHERE c.ruta_id = %s AND COALESCE(c.empresa_id, 1) = %s
            ORDER BY COALESCE(c.orden, c.id) ASC, c.id ASC
        """, (rid, emp_id))
        filas = cursor.fetchall()

    total_capital = 0.0
    total_cobrar = 0.0
    total_pagado = 0.0
    total_saldo = 0.0
    filas_html = []

    for idx, r in enumerate(filas, start=1):
        d = dict(r)
        cap = float(d.get("monto") or d.get("capital_prestado") or 0)
        tot = float(d.get("monto_total") or 0)
        pag = float(d.get("total_pagado") or 0)
        sal = max(0.0, round(tot - pag, 2))
        cuotas = d.get("cuotas") or d.get("cuotas_totales") or 0
        v_cuota = float(d.get("valor_cuota") or 0)
        fecha_cred = str(d.get("fecha_inicio") or d.get("fecha_credito") or "").strip()[:10]
        estado = str(d.get("estado") or "Activo")

        total_capital += cap
        total_cobrar += tot
        total_pagado += pag
        total_saldo += sal

        filas_html.append(f"""
        <tr>
            <td>{idx}</td>
            <td><strong>{d.get('nombre') or ''}</strong><br><span class="sub">{d.get('identificacion') or 'S/N'} • {d.get('telefono') or 'S/N'}</span></td>
            <td>{d.get('frecuencia') or 'Diaria'}<br><span class="sub">{cuotas} cuotas</span></td>
            <td class="num">{moneda}{cap:,.2f}</td>
            <td class="num">{moneda}{tot:,.2f}</td>
            <td class="num ok">{moneda}{pag:,.2f}</td>
            <td class="num bold">{moneda}{sal:,.2f}</td>
            <td class="num">{moneda}{v_cuota:,.2f}</td>
            <td>{fecha_cred}</td>
            <td>{estado}</td>
        </tr>
        """)

    tabla_body = "".join(filas_html) or '<tr><td colspan="10" style="text-align:center; padding:18px; color:#64748b;">No hay clientes registrados en esta ruta.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Reporte de Cartera - {nombre_ruta}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: #f1f5f9; color: #0f172a; }}
        .sheet {{ max-width: 1100px; margin: 0 auto; background: #fff; padding: 24px; border-radius: 14px; box-shadow: 0 4px 16px rgba(15,23,42,0.08); }}
        .bar {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 10px; }}
        .btn {{ background: #0f2b5c; color: #fff; border: none; padding: 10px 16px; border-radius: 10px; font-weight: 800; font-size: 13px; cursor: pointer; text-decoration: none; }}
        .btn-sec {{ background: #e2e8f0; color: #334155; }}
        .head {{ border-bottom: 2px solid #0f2b5c; padding-bottom: 12px; margin-bottom: 16px; display: flex; justify-content: space-between; align-items: flex-end; }}
        .head h1 {{ margin: 0; font-size: 20px; color: #0f2b5c; }}
        .head p {{ margin: 3px 0 0 0; font-size: 12px; color: #475569; }}
        .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 16px; }}
        .kpi {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 10px 12px; }}
        .kpi span {{ display: block; font-size: 10px; font-weight: 800; color: #64748b; text-transform: uppercase; }}
        .kpi strong {{ display: block; font-size: 16px; margin-top: 3px; color: #0f172a; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 11.5px; }}
        th {{ background: #0f2b5c; color: #fff; text-align: left; padding: 8px 6px; font-size: 10.5px; text-transform: uppercase; }}
        td {{ padding: 7px 6px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
        .num {{ text-align: right; white-space: nowrap; }}
        .bold {{ font-weight: 800; color: #0f2b5c; }}
        .ok {{ color: #15803d; font-weight: 700; }}
        .sub {{ font-size: 10px; color: #64748b; }}
        @media print {{
            body {{ background: #fff; padding: 0; }}
            .sheet {{ box-shadow: none; padding: 0; max-width: 100%; }}
            .no-print {{ display: none !important; }}
            @page {{ size: landscape; margin: 10mm; }}
        }}
    </style>
</head>
<body>
<div class="sheet">
    <div class="bar no-print">
        <a href="javascript:window.close()" class="btn btn-sec">← Cerrar</a>
        <button type="button" onclick="window.print()" class="btn">Guardar como PDF / Imprimir</button>
    </div>
    <div class="head">
        <div>
            <h1>AVANTA MASTER • Reporte de Cartera</h1>
            <p><strong>{nombre_ruta}</strong> • Cobrador: {cobrador} • Total clientes: {len(filas)}</p>
        </div>
        <div style="text-align:right; font-size:11.5px; color:#475569;">
            Emitido: <strong>{fecha_hoy}</strong>
        </div>
    </div>
    <div class="kpis">
        <div class="kpi"><span>Capital Prestado</span><strong>{moneda}{total_capital:,.2f}</strong></div>
        <div class="kpi"><span>Total con Interés</span><strong>{moneda}{total_cobrar:,.2f}</strong></div>
        <div class="kpi"><span>Total Cobrado</span><strong style="color:#15803d;">{moneda}{total_pagado:,.2f}</strong></div>
        <div class="kpi"><span>Saldo Pendiente</span><strong style="color:#0f2b5c;">{moneda}{total_saldo:,.2f}</strong></div>
    </div>
    <table>
        <thead>
            <tr>
                <th>#</th>
                <th>Cliente</th>
                <th>Modalidad</th>
                <th class="num">Capital</th>
                <th class="num">Total</th>
                <th class="num">Pagado</th>
                <th class="num">Saldo</th>
                <th class="num">Cuota</th>
                <th>Fecha</th>
                <th>Estado</th>
            </tr>
        </thead>
        <tbody>{tabla_body}</tbody>
    </table>
</div>
<script>
    window.addEventListener('load', function() {{
        setTimeout(function() {{ window.print(); }}, 350);
    }});
</script>
</body>
</html>"""

@app.route("/api/empresas/crear", methods=["POST"])
@dueno_required
def api_crear_empresa():
    if not session.get("super_admin"):
        return redirect("/")
    import uuid
    nombre = str(request.form.get("nombre") or "").strip().upper()
    u_dueno = str(request.form.get("usuario_dueno") or "").strip()
    c_dueno = str(request.form.get("clave_dueno") or "").strip()
    if nombre and u_dueno and len(c_dueno) >= 12:
        cod = "EMP-" + uuid.uuid4().hex[:6].upper()
        f_hoy = ahora_local().strftime("%Y-%m-%d %H:%M")
        conn = get_db()
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO empresas (nombre, codigo, usuario_dueno, clave_dueno, estado, fecha_creacion)
                VALUES (%s, %s, %s, %s, 'Activa', %s)
                RETURNING id
            """, (nombre, cod, u_dueno, generate_password_hash(c_dueno), f_hoy))
            nueva_emp_id = int(dict(cursor.fetchone())["id"])
            cod_r = uuid.uuid4().hex[:10]
            cursor.execute("""
                INSERT INTO rutas (nombre, codigo_app, usuario_cobrador, clave_cobrador, estado, gps_habilitado, fecha_creacion, empresa_id)
                VALUES ('RUTA - 01', %s, %s, %s, 'Activa', 1, %s, %s)
            """, (cod_r, u_dueno + "_cob1", generate_password_hash(c_dueno), f_hoy, nueva_emp_id))
        conn.commit()
    return redirect("/")

@app.route("/api/empresas/seleccionar/<int:emp_id>")
@dueno_required
def api_seleccionar_empresa(emp_id):
    if not session.get("super_admin"):
        return redirect("/")
    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id, nombre FROM empresas WHERE id = %s AND LOWER(estado) = 'activa'", (emp_id,))
        emp = cursor.fetchone()
        if emp:
            emp_d = dict(emp)
            session["empresa_id"] = int(emp_d["id"])
            session["empresa_nombre"] = emp_d["nombre"]
            session.pop("ruta_activa_id", None)
    return redirect("/rutas")

@app.route("/api/empresas/estado/<int:emp_id>", methods=["POST"])
@dueno_required
def api_estado_empresa(emp_id):
    if not session.get("super_admin") or emp_id == 1:
        return redirect("/")
    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("UPDATE empresas SET estado = CASE WHEN estado = 'Activa' THEN 'Suspendida' ELSE 'Activa' END WHERE id = %s", (emp_id,))
    conn.commit()
    return redirect("/")

@app.route("/")
@dueno_required
def dashboard_gerencial():
    emp_id_actual = int(session.get("empresa_id") or 1)
    es_super_admin = bool(session.get("super_admin"))
    if not request.args.get("ruta") and not session.get("ruta_activa_id"):
        return redirect("/rutas")
    ruta_id_actual = int(session.get("ruta_activa_id") or 1)
    nombre_ruta = "Sin ruta asignada"
    empresas_lista = []

    filtro_estado = request.args.get("estado", "Todos")
    hoy_str = ahora_local().date().isoformat()
    conn = get_db()

    try:
        with conn.cursor() as cursor:
            if es_super_admin:
                cursor.execute("SELECT * FROM empresas ORDER BY id ASC")
                empresas_lista = [dict(e) for e in cursor.fetchall()]

            cursor.execute("SELECT nombre, COALESCE(empresa_id, 1) AS empresa_id FROM rutas WHERE id = %s", (ruta_id_actual,))
            r_nom = cursor.fetchone()
            if not r_nom or int((dict(r_nom).get("empresa_id") or 1)) != emp_id_actual:
                cursor.execute("SELECT id, nombre FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC LIMIT 1", (emp_id_actual,))
                r_prim = cursor.fetchone()
                if r_prim:
                    r_prim_d = dict(r_prim)
                    ruta_id_actual = int(r_prim_d["id"])
                    session["ruta_activa_id"] = ruta_id_actual
                    nombre_ruta = str(r_prim_d["nombre"])
                else:
                    return redirect("/rutas")
            else:
                nombre_ruta = str(dict(r_nom)["nombre"])
            cursor.execute("SELECT id, nombre FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC", (emp_id_actual,))
            rutas_empresa = [dict(r) for r in cursor.fetchall()]
            # 1. Recaudación en tiempo real recolectada únicamente dentro de la jornada abierta
            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (ruta_id_actual,))
            rc_aut = cursor.fetchone()
            esta_abierta = str(dict(rc_aut).get("valor") if rc_aut else "0").strip() == "1"

            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (ruta_id_actual,))
            rj_act = cursor.fetchone()
            turno_act_g = str(dict(rj_act).get("valor") if rj_act else "").strip()

            if esta_abierta and turno_act_g:
                cursor.execute("""
                    SELECT COALESCE(SUM(monto), 0) AS total
                    FROM balance_movimientos
                    WHERE ruta_id = %s
                      AND tipo = 'Entrada'
                      AND categoria = 'Cobranza'
                      AND fecha = %s
                """, (ruta_id_actual, turno_act_g))
                recaudo_hoy = Decimal(str(dict(cursor.fetchone()).get("total") or "0.00"))
            else:
                recaudo_hoy = Decimal("0.00")

            # 2. Capital neto real activo colocado en calle en esta ruta
            cursor.execute("""
                SELECT COALESCE(SUM(GREATEST(0, c.monto_total - COALESCE(p.total_pagado, 0))), 0) AS total
                FROM clientes c
                LEFT JOIN (
                    SELECT cliente_id, COALESCE(SUM(valor_pagado), 0) AS total_pagado
                    FROM pagos WHERE ruta_id = %s GROUP BY cliente_id
                ) p ON c.id = p.cliente_id
                WHERE c.ruta_id = %s AND c.estado = 'Activo'
            """, (ruta_id_actual, ruta_id_actual))
            capital_en_calle = Decimal(str(cursor.fetchone()["total"]))

            # 3. Fondo neto disponible de microseguros de esta ruta (ingresos menos retiros)
            cursor.execute("""
                SELECT
                    COALESCE(SUM(CASE
                        WHEN LOWER(TRIM(tipo)) IN ('entrada', 'ingreso')
                         AND (LOWER(COALESCE(concepto, '')) LIKE '%%microseguro%%' OR LOWER(COALESCE(categoria, '')) LIKE '%%microseguro%%')
                        THEN monto ELSE 0 END), 0) -
                    COALESCE(SUM(CASE
                        WHEN LOWER(TRIM(tipo)) IN ('salida', 'egreso', 'retiro')
                         AND (LOWER(COALESCE(categoria, '')) LIKE '%%retiro microseguro%%' OR LOWER(COALESCE(concepto, '')) LIKE '%%retiro de fondo de microseguros%%')
                        THEN monto ELSE 0 END), 0) AS total
                FROM balance_movimientos
                WHERE ruta_id = %s
            """, (ruta_id_actual,))
            total_seguros = max(Decimal("0.00"), Decimal(str(cursor.fetchone()["total"] or "0")))

            # 3.5. Recaudo esperado hoy y porcentaje de efectividad
            cursor.execute("""
                SELECT COALESCE(SUM(c.valor_cuota), 0) AS total
                FROM clientes c
                WHERE c.ruta_id = %s AND c.estado = 'Activo'
                  AND (
                      LOWER(TRIM(COALESCE(c.frecuencia, 'Diaria'))) = 'diaria'
                      OR EXISTS (
                          SELECT 1 FROM pagos p
                          WHERE p.cliente_id = c.id
                            AND ((p.pagado = 0 AND p.fecha <= %s) OR LEFT(COALESCE(p.fecha_pago_real::text, ''), 10) = %s)
                      )
                  )
            """, (ruta_id_actual, hoy_str, hoy_str))
            esperado_hoy = Decimal(str(cursor.fetchone()["total"] or "0.00"))
            efectividad_hoy = round(min(100.0, (float(recaudo_hoy) / float(esperado_hoy)) * 100.0), 1) if esperado_hoy > 0 else 0.0

            # 4. Consulta gerencial de clientes de esta ruta (incluye abonos parciales)
            query_base = """
                SELECT c.id, c.nombre, COALESCE(c.monto, 0) AS monto, c.monto_total, c.frecuencia, c.estado, c.valor_cuota,
                       COALESCE(p.total_pagado, 0) AS total_pagado
                FROM clientes c
                LEFT JOIN (
                    SELECT cliente_id, COALESCE(SUM(valor_pagado), 0) AS total_pagado
                    FROM pagos WHERE ruta_id = %s GROUP BY cliente_id
                ) p ON c.id = p.cliente_id
                WHERE c.ruta_id = %s
            """
            if filtro_estado != "Todos":
                val_buscar = "Lista Negra" if filtro_estado == "Bloqueado" else filtro_estado
                query_base += " AND c.estado = %s"
                cursor.execute(query_base + " ORDER BY c.id DESC", (ruta_id_actual, ruta_id_actual, val_buscar))
            else:
                cursor.execute(query_base + " ORDER BY c.id DESC", (ruta_id_actual, ruta_id_actual))

            filas_clientes = cursor.fetchall()
            clientes = []
            for f in filas_clientes:
                c_dict = dict(f)
                if c_dict["estado"] == "Lista Negra":
                    c_dict["estado"] = "Bloqueado"
                clientes.append(c_dict)

            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (ruta_id_actual,))
            row_caja = cursor.fetchone()
            val_caja = str(row_caja["valor"] if isinstance(row_caja, dict) else (row_caja[0] if row_caja else "0")).strip()
            caja_abierta = (val_caja == "1")

            balance_maestro = Decimal("0.00")
            gastos_hoy = Decimal("0.00")
            movimientos_hoy = []
            todas_movs = []
            try:
                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (ruta_id_actual,))
                row_base = cursor.fetchone()
                raw_b = str(dict(row_base).get("valor") if row_base else "0").strip()
                base_val = Decimal(raw_b) if raw_b else Decimal("0.00")

                entradas_mov = Decimal("0.00")
                salidas_mov = Decimal("0.00")

                if turno_act_g:
                    cursor.execute("SELECT * FROM balance_movimientos WHERE ruta_id = %s AND fecha = %s ORDER BY id DESC", (ruta_id_actual, turno_act_g))
                else:
                    cursor.execute("SELECT * FROM balance_movimientos WHERE ruta_id = %s AND LEFT(COALESCE(fecha::text, ''), 10) = %s ORDER BY id DESC", (ruta_id_actual, hoy_str))
                todas_movs = [dict(r) for r in cursor.fetchall()]
                for m in todas_movs:
                    t_m = str(m.get("tipo") or "").strip().lower()
                    m_val = Decimal(str(m.get("monto") or "0"))
                    cat_m = str(m.get("categoria") or "").strip().lower()
                    c_m = str(m.get("concepto") or "")
                    c_low = c_m.lower()
                    f_m = str(m.get("fecha") or m.get("fecha_movimiento") or m.get("created_at") or "")

                    met_m = str(m.get("metodo_pago") or "efectivo").strip().lower()
                    if t_m in ("ingreso", "entrada", "inyeccion", "base", "abono"):
                        if not (cat_m == "cobranza" and "transfer" in met_m):
                            entradas_mov += m_val
                    elif t_m in ("egreso", "gasto", "retiro", "salida", "credito"):
                        salidas_mov += m_val

                    es_entrega_cred = ("credito" in c_low or "crédito" in c_low or "credito" in cat_m or "crédito" in cat_m or "préstamo" in c_low or "renovación" in c_low)
                    es_retiro_ger = ("retiro" in cat_m or "bóveda" in cat_m or "boveda" in cat_m)
                    if t_m in ("egreso", "gasto", "salida") and not es_entrega_cred and not es_retiro_ger:
                        gastos_hoy += m_val
                    if len(movimientos_hoy) < 30:
                        movimientos_hoy.append({
                            "id": m.get("id"),
                            "tipo": m.get("tipo") or "Movimiento",
                            "categoria": m.get("categoria") or "Operativo",
                            "concepto": c_m,
                            "monto": m_val,
                            "fecha": f_m
                        })

                balance_maestro = (base_val + entradas_mov - salidas_mov) if (esta_abierta and turno_act_g) else base_val
            except Exception as err_mov:
                print(f"Aviso balance_movimientos: {err_mov}")

            capital_prestado = Decimal("0.00")
            utilidad_bruta = Decimal("0.00")
            utilidad_neta = Decimal("0.00")
            historial_cierres = []
            try:
                cursor.execute("SELECT monto, monto_total FROM clientes WHERE ruta_id = %s AND estado != 'Inactivo'", (ruta_id_actual,))
                for r_cli in cursor.fetchall():
                    dc = dict(r_cli)
                    tot_cli = Decimal(str(dc.get("monto_total") or "0"))
                    cap_cli = Decimal(str(dc.get("monto") or dc.get("monto_capital") or dc.get("capital") or "0"))
                    if cap_cli <= 0 and tot_cli > 0:
                        cap_cli = (tot_cli / Decimal("1.20")).quantize(Decimal("0.01"))
                    capital_prestado += cap_cli
                    if tot_cli > cap_cli:
                        utilidad_bruta += (tot_cli - cap_cli)

                gastos_totales_hist = Decimal("0.00")
                for m in todas_movs:
                    t_m = str(m.get("tipo") or "").strip().lower()
                    cat_m = str(m.get("categoria") or "").strip().lower()
                    c_low = str(m.get("concepto") or "").strip().lower()
                    es_cred = ("credito" in c_low or "crédito" in c_low or "credito" in cat_m or "crédito" in cat_m)
                    es_retiro_ger = ("retiro" in cat_m or "bóveda" in cat_m or "boveda" in cat_m)
                    if t_m in ("egreso", "gasto", "salida") and not es_cred and not es_retiro_ger:
                        gastos_totales_hist += Decimal(str(m.get("monto") or "0"))

                utilidad_neta = utilidad_bruta - gastos_totales_hist

                cursor.execute("SELECT llave, valor FROM configuracion WHERE ruta_id = %s AND llave LIKE 'cierre_caja_%%' ORDER BY llave DESC LIMIT 30", (ruta_id_actual,))
                import json as _json_ci
                import re as _re_ci
                for r_ci in cursor.fetchall():
                    dci = dict(r_ci)
                    f_ci = str(dci.get("llave") or "").replace("cierre_caja_", "")
                    raw_v = str(dci.get("valor") or "").strip()
                    esp_v = ent_v = dif_v = Decimal("0.00")
                    if raw_v.startswith("{"):
                        try:
                            obj_v = _json_ci.loads(raw_v)
                            esp_v = Decimal(str(obj_v.get("esperado") or obj_v.get("efectivo_sistema") or "0"))
                            ent_v = Decimal(str(obj_v.get("entregado") or obj_v.get("efectivo_real") or "0"))
                            dif_v = Decimal(str(obj_v.get("diferencia") or (ent_v - esp_v)))
                        except Exception:
                            pass
                    else:
                        nums = _re_ci.findall(r"[-+]?\d*\.\d+|\d+", raw_v)
                        if len(nums) >= 2:
                            esp_v = Decimal(nums[0])
                            ent_v = Decimal(nums[1])
                            dif_v = Decimal(nums[2]) if len(nums) >= 3 else (ent_v - esp_v)
                        elif len(nums) == 1:
                            esp_v = ent_v = Decimal(nums[0])
                    historial_cierres.append({
                        "fecha": f_ci,
                        "esperado": esp_v,
                        "entregado": ent_v,
                        "diferencia": dif_v
                    })
            except Exception as err_m2:
                print(f"Aviso modulo 2: {err_m2}")

            fecha_ref_pend = turno_act_g[:10] if (esta_abierta and turno_act_g) else hoy_str
            cursor.execute("""
                SELECT c.id, c.nombre, c.telefono, c.frecuencia, c.valor_cuota,
                       GREATEST(0, c.monto_total - COALESCE((SELECT SUM(p2.valor_pagado) FROM pagos p2 WHERE p2.cliente_id = c.id), 0)) AS saldo_real
                FROM clientes c
                WHERE c.ruta_id = %s AND c.estado = 'Activo'
                  AND GREATEST(0, c.monto_total - COALESCE((SELECT SUM(p2.valor_pagado) FROM pagos p2 WHERE p2.cliente_id = c.id), 0)) > 0
                  AND LEFT(COALESCE(c.fecha_gestion::text, ''), 10) <> %s
                  AND NOT EXISTS (
                      SELECT 1 FROM pagos p
                      WHERE p.cliente_id = c.id
                        AND LEFT(COALESCE(p.fecha_pago_real::text, ''), 10) = %s
                        AND COALESCE(p.valor_pagado, 0) > 0
                  )
                ORDER BY c.nombre ASC
            """, (ruta_id_actual, fecha_ref_pend, fecha_ref_pend))
            clientes_pendientes_hoy = [dict(r) for r in cursor.fetchall()]
            transferencias_hoy = []
            total_transferencias_hoy = Decimal("0.00")
            try:
                cursor.execute("""
                    SELECT p.id, c.id AS cliente_id, c.nombre, COALESCE(c.telefono, '') AS telefono,
                           COALESCE(p.valor_pagado, 0) AS monto,
                           COALESCE(p.fecha_pago_real::text, p.fecha::text, '') AS fecha_hora,
                           COALESCE(p.metodo_pago, 'Transferencia') AS metodo_pago
                    FROM pagos p
                    JOIN clientes c ON c.id = p.cliente_id
                    WHERE p.ruta_id = %s
                      AND COALESCE(p.valor_pagado, 0) > 0
                      AND LEFT(COALESCE(p.fecha_pago_real::text, p.fecha::text, ''), 10) = %s
                      AND LOWER(COALESCE(p.metodo_pago, '')) LIKE '%%transfer%%'
                    ORDER BY p.id DESC
                """, (ruta_id_actual, fecha_ref_pend))
                for rt in cursor.fetchall():
                    dt = dict(rt)
                    m_tr = Decimal(str(dt.get("monto") or "0"))
                    total_transferencias_hoy += m_tr
                    transferencias_hoy.append({
                        "cliente_id": dt.get("cliente_id"),
                        "nombre": dt.get("nombre") or "Cliente",
                        "telefono": dt.get("telefono") or "",
                        "monto": m_tr,
                        "fecha_hora": str(dt.get("fecha_hora") or "")[:16],
                        "metodo_pago": dt.get("metodo_pago") or "Transferencia"
                    })
            except Exception as err_tr:
                print(f"Aviso transferencias_hoy: {err_tr}")

            cursor.execute(
                "SELECT llave, valor FROM configuracion WHERE ruta_id = %s AND llave IN ('empresa_nombre', 'empresa_telefono', 'ticket_encabezado')",
                (ruta_id_actual,)
            )
            cfg_id_map = {str(dict(r)["llave"]): str(dict(r)["valor"] or "") for r in cursor.fetchall()}
            cfg_identidad = {
                "empresa_nombre": cfg_id_map.get("empresa_nombre") or session.get("empresa_nombre", "AVANTA PAGOS"),
                "empresa_telefono": cfg_id_map.get("empresa_telefono") or "",
                "ticket_encabezado": cfg_id_map.get("ticket_encabezado") or "¡BIENVENIDO A AVANTA PAGOS!",
            }
    except Exception as e:
        print(f"Error en consultas de auditoria gerencial: {e}")
        recaudo_hoy = capital_en_calle = total_seguros = balance_maestro = gastos_hoy = capital_prestado = utilidad_bruta = utilidad_neta = Decimal("0.00")
        clientes = []
        movimientos_hoy = []
        historial_cierres = []
        caja_abierta = False
        cfg_identidad = {"empresa_nombre": "AVANTA PAGOS", "empresa_telefono": "", "ticket_encabezado": "¡BIENVENIDO A AVANTA PAGOS!"}
        esperado_hoy = Decimal("0.00")
        efectividad_hoy = 0.0
        rutas_empresa = []
        clientes_pendientes_hoy = []
        transferencias_hoy = []
        total_transferencias_hoy = Decimal("0.00")
    finally:
        pass

    return render_template_string(HTML_DASHBOARD, transferencias_hoy=transferencias_hoy, total_transferencias_hoy=total_transferencias_hoy, clientes_pendientes_hoy=clientes_pendientes_hoy, esperado_hoy=esperado_hoy, efectividad_hoy=efectividad_hoy, cfg_identidad=cfg_identidad, clientes=clientes, recaudo_hoy=recaudo_hoy, capital_en_calle=capital_en_calle, total_seguros=total_seguros, f_actual=filtro_estado, caja_abierta=caja_abierta, balance_maestro=balance_maestro, gastos_hoy=gastos_hoy, movimientos_hoy=movimientos_hoy, capital_prestado=capital_prestado, utilidad_bruta=utilidad_bruta, utilidad_neta=utilidad_neta, historial_cierres=historial_cierres, nombre_ruta=nombre_ruta, empresas_lista=empresas_lista, es_super_admin=es_super_admin, rutas_empresa=rutas_empresa, ruta_id_actual=ruta_id_actual, empresa_nombre=session.get("empresa_nombre", "AVANTA MATRIZ")
)

@app.route("/admin/dar-pase", methods=["POST"])
@dueno_required
def dar_pase_cobrador():
    """🔒 CONEXIÓN DIRECTA CON COBRADOR: Abre la jornada limpiando cierres previos en Neon"""
    rid = int(session.get("ruta_activa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            from datetime import datetime, timedelta
            ahora_ec = datetime.utcnow() - timedelta(hours=5)
            nueva_jornada_id = ahora_ec.strftime("%Y-%m-%d_%H%M%S")

            cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave IN ('caja_autorizada', 'fecha_jornada_activa', 'cierre_realizado', 'caja_sellada')", (rid,))
            cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_autorizada', '1', %s)", (rid,))
            cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('fecha_jornada_activa', %s, %s)", (nueva_jornada_id, rid))
            cursor.execute("UPDATE clientes SET fecha_gestion = NULL WHERE ruta_id = %s AND estado = 'Activo'", (rid,))
            conn.commit()
    except Exception as e:
        print(f"Error al otorgar pase de jornada: {e}")
        conn.rollback()
    return redirect("/?ruta=1")

@app.route("/admin/cerrar-caja", methods=["POST"])
@dueno_required
def cerrar_caja_remoto():
    """Cierre remoto real: consolida el saldo en caja_base, guarda el cierre y bloquea la ruta."""
    import json as _json_cr
    rid = int(session.get("ruta_activa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (rid,))
            rca = cursor.fetchone()
            esta_abierta = str(dict(rca).get("valor") if rca else "0").strip() == "1"

            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (rid,))
            rfj = cursor.fetchone()
            turno_act = str(dict(rfj).get("valor") if rfj else "").strip()

            if esta_abierta and turno_act:
                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (rid,))
                rb = cursor.fetchone()
                base_val = Decimal(str(dict(rb).get("valor") or "0").strip() or "0") if rb else Decimal("0.00")

                cursor.execute("""
                    SELECT
                        COALESCE(SUM(CASE
                            WHEN LOWER(TRIM(tipo)) IN ('ingreso', 'entrada', 'inyeccion', 'base', 'abono')
                             AND NOT (LOWER(TRIM(COALESCE(categoria, ''))) = 'cobranza' AND LOWER(COALESCE(metodo_pago, '')) LIKE '%%transfer%%')
                            THEN monto ELSE 0 END), 0) -
                        COALESCE(SUM(CASE
                            WHEN LOWER(TRIM(tipo)) IN ('egreso', 'gasto', 'retiro', 'salida', 'credito')
                            THEN monto ELSE 0 END), 0) AS neto
                    FROM balance_movimientos
                    WHERE ruta_id = %s AND fecha = %s
                """, (rid, turno_act))
                neto_movs = Decimal(str(dict(cursor.fetchone() or {}).get("neto") or "0.00"))
                saldo_final = (base_val + neto_movs).quantize(Decimal("0.01"))

                # Actualizar caja_base para que Avanta Pagos inicie con este saldo real
                cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = 'caja_base'", (rid,))
                cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_base', %s, %s)", (f"{saldo_final:.2f}", rid))

                # Guardar registro en el historial de cierres
                llave_cierre = f"cierre_caja_{turno_act}"
                payload_cierre = _json_cr.dumps({
                    "esperado": float(saldo_final),
                    "entregado": float(saldo_final),
                    "diferencia": 0.0,
                    "origen": "cierre_remoto_master"
                })
                cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = %s", (rid, llave_cierre))
                cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES (%s, %s, %s)", (llave_cierre, payload_cierre, rid))

            cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave IN ('caja_autorizada', 'fecha_jornada_activa')", (rid,))
            cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_autorizada', '0', %s)", (rid,))
        conn.commit()
    except Exception as e:
        print(f"Error al cerrar caja remoto: {e}")
        conn.rollback()
    return redirect("/?ruta=1")

@app.route("/admin/anular-movimiento/<int:mov_id>", methods=["POST"])
@dueno_required
@solo_dueno_required
def anular_movimiento_gerencia(mov_id):
    """Elimina un gasto o egreso no autorizado de la ruta activa."""
    rid = int(session.get("ruta_activa_id") or 1)
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM balance_movimientos WHERE id = %s AND ruta_id = %s AND COALESCE(empresa_id, 1) = %s",
                (mov_id, rid, emp_id)
            )
        conn.commit()
    except Exception as e:
        print(f"Error al anular movimiento: {e}")
        conn.rollback()
    return redirect("/?ruta=1")


@app.route("/admin/guardar-identidad", methods=["POST"])
@dueno_required
def guardar_identidad_ruta():
    """Guarda los datos comerciales y de recibo que el cobrador no puede modificar."""
    rid = int(session.get("ruta_activa_id") or 1)
    valores = {
        "empresa_nombre": str(request.form.get("empresa_nombre") or "AVANTA PAGOS").strip(),
        "empresa_telefono": str(request.form.get("empresa_telefono") or "").strip(),
        "ticket_encabezado": str(request.form.get("ticket_encabezado") or "¡BIENVENIDO A AVANTA PAGOS!").strip(),
    }
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            for llave, val in valores.items():
                cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = %s", (rid, llave))
                cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES (%s, %s, %s)", (llave, val, rid))
        conn.commit()
    except Exception as e:
        print(f"Error al guardar identidad de ruta: {e}")
        conn.rollback()
    return redirect("/?ruta=1")

@app.route("/admin/cambiar-estado/<int:cliente_id>", methods=["POST"])
@dueno_required
def cambiar_estado(cliente_id):
    """🚫 CONTROL REMOTO: Envía o remueve clientes de la Lista Negra (Bloqueados) para sacarlos de la calle"""
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT estado FROM clientes WHERE id = %s", (cliente_id,))
            res = cursor.fetchone()
            if res:
                nuevo_estado = "Lista Negra" if res["estado"] == "Activo" else "Activo"
                cursor.execute("UPDATE clientes SET estado = %s, enrutado_forzado = 0 WHERE id = %s", (nuevo_estado, cliente_id))
        conn.commit()
    except Exception as e:
        print(f"Error al alternar estado de cartera: {e}")
        conn.rollback()
    return redirect("/")

@app.route("/admin/eliminar-cliente/<int:cliente_id>", methods=["POST"])
@dueno_required
@solo_dueno_required
def eliminar_cliente(cliente_id):
    """🗑️ DESTRUCCIÓN EN CASCADA COMPLETA: Borra al deudor, sus pagos y limpia sus flujos de balance"""
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT nombre FROM clientes WHERE id = %s", (cliente_id,))
            res_c = cursor.fetchone()
            
            if res_c:
                nombre_cliente = res_c["nombre"]
                cursor.execute("DELETE FROM balance_movimientos WHERE concepto LIKE %s", (f"%{nombre_cliente}%",))
                
            cursor.execute("DELETE FROM pagos WHERE cliente_id = %s", (cliente_id,))
            cursor.execute("DELETE FROM clientes WHERE id = %s", (cliente_id,))
        conn.commit()
    except Exception as e:
        print(f"Error crítico en el borrado en cascada desde gerencia: {e}")
        conn.rollback()
    return redirect("/")

@app.route("/admin/trasladar-cliente", methods=["POST"])
@dueno_required
def trasladar_cliente_ruta():
    """Traslada un cliente y su historial de pagos a otra ruta de la misma empresa."""
    emp_id = int(session.get("empresa_id") or 1)
    cid = int(request.form.get("cliente_id") or 0)
    nueva_ruta_id = int(request.form.get("nueva_ruta_id") or 0)
    if not cid or not nueva_ruta_id:
        return redirect("/?ruta=1")
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (nueva_ruta_id, emp_id))
            if cursor.fetchone():
                cursor.execute("UPDATE clientes SET ruta_id = %s WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (nueva_ruta_id, cid, emp_id))
                cursor.execute("UPDATE pagos SET ruta_id = %s WHERE cliente_id = %s AND COALESCE(empresa_id, 1) = %s", (nueva_ruta_id, cid, emp_id))
        conn.commit()
    except Exception as e:
        print(f"Error al trasladar cliente: {e}")
        conn.rollback()
    return redirect("/?ruta=1")

@app.route("/api/formatear_bd", methods=["POST"])
@dueno_required
def api_formatear_bd():
    # El antiguo TRUNCATE borraba tablas completas compartidas por todas las empresas.
    # Se deshabilita en producción; los reinicios se harán mediante un proceso de soporte
    # específico de tenant y con respaldo verificado.
    return jsonify({
        "status": "error",
        "message": "El formateo global está deshabilitado para proteger los datos multiempresa. Solicita un mantenimiento aislado de la empresa."
    }), 410

@app.route("/api/descargar_respaldo")
@dueno_required
def api_descargar_respaldo():
    import json
    from flask import Response
    emp_id = int(session.get("empresa_id") or 0)
    conn = get_db()
    respaldo = {"fecha_respaldo": datetime.now().isoformat(), "empresa_id": emp_id, "tablas": {}, "omitidas": []}
    with conn.cursor() as cursor:
        for tabla in ["clientes", "pagos", "balance_movimientos", "cierres_caja", "configuracion", "rutas"]:
            cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s", (tabla,))
            cols = {r["column_name"] for r in cursor.fetchall()}
            if not cols:
                continue
            if "empresa_id" in cols and tabla == "rutas":
                cols_sin_clave = sorted(cols - {"clave_cobrador"})
                cursor.execute(f"SELECT {', '.join(cols_sin_clave)} FROM rutas WHERE empresa_id = %s", (emp_id,))
            elif "empresa_id" in cols:
                cursor.execute(f"SELECT * FROM {tabla} WHERE empresa_id = %s", (emp_id,))
            elif "ruta_id" in cols:
                cursor.execute(f"SELECT * FROM {tabla} WHERE ruta_id IN (SELECT id FROM rutas WHERE COALESCE(empresa_id, 1) = %s)", (emp_id,))
            else:
                respaldo["omitidas"].append({"tabla": tabla, "motivo": "No tiene columna de empresa_id ni ruta_id; se evita exportación global."})
                continue
            respaldo["tablas"][tabla] = [dict(r) for r in cursor.fetchall()]
    contenido = json.dumps(respaldo, indent=2, default=str, ensure_ascii=False)
    nombre_arch = f"Respaldo_Avanta_Empresa_{emp_id}_{date.today().isoformat()}.json"
    return Response(contenido, mimetype="application/json", headers={"Content-Disposition": f"attachment; filename={nombre_arch}"})

@app.route("/api/movimiento_capital", methods=["POST"])
@dueno_required
def api_movimiento_capital():
    data = request.get_json(silent=True) or {}
    tipo_op = str(data.get("tipo") or "INYECCION").upper()
    monto = Decimal(str(data.get("monto") or "0")).quantize(Decimal("0.01"))
    concepto_usr = str(data.get("concepto") or "").strip()
    if monto <= 0:
        return jsonify({"status": "error", "message": "Monto inválido"}), 400

    es_retiro = tipo_op.startswith("RETIRO")
    tipo_bd = "Salida" if es_retiro else "Entrada"

    if tipo_op == "RETIRO_GANANCIA":
        categoria_bd = "Retiro Ganancia"
        concepto_bd = concepto_usr or "Retiro de ganancia neta por gerencia"
    elif tipo_op == "RETIRO_SEGURO":
        categoria_bd = "Retiro Microseguro"
        concepto_bd = concepto_usr or "Retiro de fondo de microseguros"
    elif tipo_op == "RETIRO":
        categoria_bd = "Retiro Dueño"
        concepto_bd = concepto_usr or "Retiro de capital por gerencia"
    else:
        categoria_bd = "Inyección Capital"
        concepto_bd = concepto_usr or "Inyección de capital por gerencia"

    rid = int(session.get("ruta_activa_id") or 0)
    emp_id = int(session.get("empresa_id") or 0)

    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s", (rid, emp_id))
        if not cursor.fetchone():
            return jsonify({"status": "error", "message": "Ruta no válida para esta empresa."}), 403

        cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (rid,))
        rca = cursor.fetchone()
        caja_abierta = str(dict(rca).get("valor") if rca else "0").strip() == "1"

        cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (rid,))
        row_fa = cursor.fetchone()
        fecha_jornada = str(dict(row_fa).get("valor") if row_fa else "").strip()

        if caja_abierta and fecha_jornada:
            # Jornada activa: se asienta en la jornada actual para que Avanta Pagos lo refleje en vivo
            cursor.execute("""
                INSERT INTO balance_movimientos (tipo, categoria, concepto, monto, fecha, ruta_id, empresa_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (tipo_bd, categoria_bd, concepto_bd, monto, fecha_jornada, rid, emp_id))
        else:
            # Caja cerrada: se ajusta caja_base directamente y se deja rastro en auditoría
            cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (rid,))
            rb = cursor.fetchone()
            base_actual = Decimal(str(dict(rb).get("valor") or "0").strip() or "0") if rb else Decimal("0.00")
            nueva_base = (base_actual - monto) if es_retiro else (base_actual + monto)

            cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = 'caja_base'", (rid,))
            cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_base', %s, %s)", (f"{nueva_base:.2f}", rid))

            fecha_auditoria = ahora_local().strftime("%Y-%m-%d_%H%M%S")
            cursor.execute("""
                INSERT INTO balance_movimientos (tipo, categoria, concepto, monto, fecha, ruta_id, empresa_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (tipo_bd, categoria_bd, concepto_bd, monto, fecha_auditoria, rid, emp_id))
    conn.commit()
    return jsonify({"status": "ok"})


@app.route("/api/reporte-rango")
@dueno_required
def api_reporte_rango():
    rid = int(session.get("ruta_activa_id") or 1)
    emp_id = int(session.get("empresa_id") or 1)
    hoy_iso = ahora_local().date().isoformat()
    desde = str(request.args.get("desde") or hoy_iso).strip()[:10]
    hasta = str(request.args.get("hasta") or hoy_iso).strip()[:10]

    recaudado = Decimal("0.00")
    colocado = Decimal("0.00")
    gastos = Decimal("0.00")
    retiros_ganancia = Decimal("0.00")
    retiros_seguro = Decimal("0.00")
    movs_cnt = 0

    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT tipo, categoria, concepto, monto
                FROM balance_movimientos
                WHERE ruta_id = %s
                  AND COALESCE(empresa_id, 1) = %s
                  AND LEFT(COALESCE(fecha::text, ''), 10) BETWEEN %s AND %s
            """, (rid, emp_id, desde, hasta))
            filas = cursor.fetchall()
            movs_cnt = len(filas)
            for m in filas:
                dm = dict(m)
                t_m = str(dm.get("tipo") or "").strip().lower()
                cat_m = str(dm.get("categoria") or "").strip().lower()
                c_low = str(dm.get("concepto") or "").strip().lower()
                m_val = Decimal(str(dm.get("monto") or "0"))

                es_anulado = any(k in cat_m or k in c_low for k in (
                    "anulad", "revers", "eliminad", "cancelad"
                ))
                if es_anulado:
                    continue

                if "retiro ganancia" in cat_m or "retiro de ganancia" in c_low:
                    retiros_ganancia += m_val
                    continue
                if "retiro microseguro" in cat_m or "retiro de fondo de microseguros" in c_low:
                    retiros_seguro += m_val
                    continue

                es_inversion = any(k in cat_m or k in c_low for k in (
                    "inversion", "inversión", "inyecc", "capital", "aporte", "base", "boveda", "bóveda", "oficina", "microseguro"
                ))
                es_cred = any(k in cat_m or k in c_low for k in (
                    "credito", "crédito", "préstamo", "prestamo", "renovación", "renovacion"
                ))

                if es_cred and t_m in ("egreso", "salida", "gasto", "prestamo", "credito"):
                    colocado += m_val
                elif not es_inversion and (cat_m == "cobranza" or t_m == "abono" or (t_m in ("entrada", "ingreso") and not es_cred)):
                    recaudado += m_val
                elif not es_inversion and t_m in ("egreso", "gasto", "salida") and "retiro" not in cat_m:
                    gastos += m_val

            # Cálculo exacto del Interés Real Cobrado según la tasa de cada cliente
            cursor.execute("""
                SELECT COALESCE(p.valor_pagado, 0) AS pagado,
                       COALESCE(c.monto, 0) AS cap,
                       COALESCE(c.monto_total, 0) AS tot
                FROM pagos p
                JOIN clientes c ON c.id = p.cliente_id
                WHERE p.ruta_id = %s
                  AND COALESCE(p.valor_pagado, 0) > 0
                  AND LEFT(COALESCE(p.fecha_pago_real::text, ''), 10) BETWEEN %s AND %s
            """, (rid, desde, hasta))
            interes_ganado = Decimal("0.00")
            for rp in cursor.fetchall():
                dp = dict(rp)
                pag_v = Decimal(str(dp.get("pagado") or "0"))
                tot_v = Decimal(str(dp.get("tot") or "0"))
                cap_v = Decimal(str(dp.get("cap") or "0"))
                if cap_v <= 0 and tot_v > 0:
                    cap_v = (tot_v / Decimal("1.20")).quantize(Decimal("0.01"))
                if tot_v > 0 and tot_v > cap_v:
                    interes_ganado += pag_v * ((tot_v - cap_v) / tot_v)

            # Respaldo si hubo recaudo en balance_movimientos sin fecha_pago_real en pagos
            if interes_ganado <= 0 and recaudado > 0:
                interes_ganado = recaudado * (Decimal("0.20") / Decimal("1.20"))

            interes_ganado = interes_ganado.quantize(Decimal("0.01"))
            capital_recuperado = max(Decimal("0.00"), recaudado - interes_ganado).quantize(Decimal("0.01"))
            ganancia_retirable = max(Decimal("0.00"), interes_ganado - gastos - retiros_ganancia).quantize(Decimal("0.01"))

            # Saldo real disponible del Fondo de Microseguros en esta ruta
            cursor.execute("""
                SELECT
                    COALESCE(SUM(CASE
                        WHEN LOWER(TRIM(tipo)) IN ('entrada', 'ingreso')
                         AND (LOWER(COALESCE(concepto, '')) LIKE '%%microseguro%%' OR LOWER(COALESCE(categoria, '')) LIKE '%%microseguro%%')
                        THEN monto ELSE 0 END), 0) AS total_ing,
                    COALESCE(SUM(CASE
                        WHEN LOWER(TRIM(tipo)) IN ('salida', 'egreso', 'retiro')
                         AND (LOWER(COALESCE(categoria, '')) LIKE '%%retiro microseguro%%' OR LOWER(COALESCE(concepto, '')) LIKE '%%retiro de fondo de microseguros%%')
                        THEN monto ELSE 0 END), 0) AS total_ret
                FROM balance_movimientos
                WHERE ruta_id = %s AND COALESCE(empresa_id, 1) = %s
            """, (rid, emp_id))
            row_ms = cursor.fetchone()
            ms_ing = Decimal(str(dict(row_ms).get("total_ing") or "0")) if row_ms else Decimal("0.00")
            ms_ret = Decimal(str(dict(row_ms).get("total_ret") or "0")) if row_ms else Decimal("0.00")
            fondo_microseguros = max(Decimal("0.00"), ms_ing - ms_ret).quantize(Decimal("0.01"))

        return jsonify({
            "status": "ok",
            "desde": desde,
            "hasta": hasta,
            "recaudado": float(recaudado),
            "colocado": float(colocado),
            "gastos": float(gastos),
            "flujo_neto": float(recaudado - colocado - gastos),
            "capital_recuperado": float(capital_recuperado),
            "interes_ganado": float(interes_ganado),
            "retiros_ganancia": float(retiros_ganancia),
            "ganancia_retirable": float(ganancia_retirable),
            "retiros_seguro": float(retiros_seguro),
            "movimientos": movs_cnt,
            "fondo_microseguros": float(fondo_microseguros)
        })
    except Exception as e:
        print(f"Error en api_reporte_rango: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/expediente_cliente/<int:cid>")
@dueno_required
def api_expediente_cliente(cid):
    import base64
    def _to_img_uri(val):
        if not val:
            return ""
        if isinstance(val, memoryview):
            val = val.tobytes()
        if isinstance(val, bytes):
            try:
                s = val.decode("utf-8").strip()
            except Exception:
                s = base64.b64encode(val).decode("utf-8")
        else:
            s = str(val).strip()
        if not s:
            return ""
        return s if s.startswith("data:image") else f"data:image/jpeg;base64,{s}"

    try:
        emp_id = int(session.get("empresa_id") or 0)
        conn = get_db()
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM clientes WHERE id = %s AND empresa_id = %s", (cid, emp_id))
            row = cursor.fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Cliente no encontrado"}), 404
            c = dict(row)
            foto_ced = _to_img_uri(c.get("foto_cedula_frente") or c.get("foto_cedula"))
            foto_neg = _to_img_uri(c.get("foto_cedula_reverso") or c.get("foto_microseguro"))

            cursor.execute("SELECT * FROM pagos WHERE cliente_id = %s AND empresa_id = %s ORDER BY id ASC", (cid, emp_id))
            cuotas = []
            for idx, r in enumerate(cursor.fetchall(), start=1):
                dq = dict(r)
                cuotas.append({
                    "id": dq.get("id"),
                    "numero_cuota": int(dq.get("numero_cuota") or dq.get("cuota_num") or dq.get("num_cuota") or idx),
                    "fecha": str(dq.get("fecha") or dq.get("fecha_cuota") or ""),
                    "valor": float(dq.get("valor") or dq.get("monto") or dq.get("valor_cuota") or 0),
                    "valor_pagado": float(dq.get("valor_pagado") or dq.get("pagado_valor") or 0),
                    "pagado": int(dq.get("pagado") or 0),
                    "fecha_pago_real": str(dq.get("fecha_pago_real") or "")
                })

            # Historial de créditos del mismo cliente (por cédula válida o por nombre exacto)
            ident_raw = str(c.get("identificacion") or "").strip()
            ident_valida = ident_raw and ident_raw.upper() not in ("N/A", "NA", "0", "SIN CEDULA", "NO REGISTRADA")
            nom_clean = str(c.get("nombre") or "").strip().lower().translate(str.maketrans("áéíóúüñ", "aeiouun"))

            if ident_valida:
                cursor.execute("""
                    SELECT c.id, c.fecha_inicio, c.monto, c.monto_total, c.cuotas, c.frecuencia, c.estado,
                           COALESCE(p.abonado, 0) AS abonado,
                           COALESCE(p.cuotas_pagadas, 0) AS cuotas_pagadas
                    FROM clientes c
                    LEFT JOIN (
                        SELECT cliente_id,
                               COALESCE(SUM(valor_pagado), 0) AS abonado,
                               SUM(CASE WHEN pagado = 1 THEN 1 ELSE 0 END) AS cuotas_pagadas
                        FROM pagos WHERE empresa_id = %s GROUP BY cliente_id
                    ) p ON p.cliente_id = c.id
                    WHERE c.empresa_id = %s
                        AND (TRIM(COALESCE(c.identificacion, '')) = %s OR TRANSLATE(LOWER(TRIM(COALESCE(c.nombre, ''))), 'áéíóúüñ', 'aeiouun') = %s)
                    ORDER BY c.id DESC
                """, (emp_id, emp_id, ident_raw, nom_clean))
            else:
                cursor.execute("""
                    SELECT c.id, c.fecha_inicio, c.monto, c.monto_total, c.cuotas, c.frecuencia, c.estado,
                           COALESCE(p.abonado, 0) AS abonado,
                           COALESCE(p.cuotas_pagadas, 0) AS cuotas_pagadas
                    FROM clientes c
                    LEFT JOIN (
                        SELECT cliente_id,
                               COALESCE(SUM(valor_pagado), 0) AS abonado,
                               SUM(CASE WHEN pagado = 1 THEN 1 ELSE 0 END) AS cuotas_pagadas
                        FROM pagos WHERE empresa_id = %s GROUP BY cliente_id
                    ) p ON p.cliente_id = c.id
                    WHERE c.empresa_id = %s
                        AND TRANSLATE(LOWER(TRIM(COALESCE(c.nombre, ''))), 'áéíóúüñ', 'aeiouun') = %s
                    ORDER BY c.id DESC
                """, (emp_id, emp_id, nom_clean))

            historial = []
            tot_prestado_hist = 0.0
            tot_abonado_hist = 0.0
            for rh in cursor.fetchall():
                dh = dict(rh)
                m_tot = float(dh.get("monto_total") or 0)
                m_cap = float(dh.get("monto") or 0)
                if m_cap <= 0 and m_tot > 0:
                    m_cap = round(m_tot / 1.20, 2)
                m_ab = float(dh.get("abonado") or 0)
                m_sal = max(0.0, m_tot - m_ab)
                est_raw = str(dh.get("estado") or "Activo")
                est_lbl = "Liquidado" if est_raw == "Inactivo" else ("Bloqueado" if est_raw == "Lista Negra" else est_raw)
                tot_prestado_hist += m_cap
                tot_abonado_hist += m_ab
                historial.append({
                    "id": dh.get("id"),
                    "fecha_inicio": str(dh.get("fecha_inicio") or "")[:10],
                    "monto": m_cap,
                    "monto_total": m_tot,
                    "cuotas": int(dh.get("cuotas") or 0),
                    "cuotas_pagadas": int(dh.get("cuotas_pagadas") or 0),
                    "frecuencia": dh.get("frecuencia") or "Diaria",
                    "estado": est_lbl,
                    "abonado": m_ab,
                    "saldo": m_sal,
                    "es_actual": int(dh.get("id") or 0) == int(cid)
                })

        cliente_clean = {
            "id": c.get("id"),
            "nombre": c.get("nombre") or "",
            "identificacion": c.get("identificacion") or "",
            "telefono": c.get("telefono") or "",
            "direccion": c.get("direccion") or "",
            "referencia": c.get("referencia") or "",
            "frecuencia": c.get("frecuencia") or "Diaria",
            "cuotas": int(c.get("cuotas") or 0),
            "monto_total": float(c.get("monto_total") or 0),
            "foto_cedula": foto_ced,
            "foto_negocio": foto_neg,
            "latitud": str(c.get("latitud") or "").strip(),
            "longitud": str(c.get("longitud") or "").strip()
        }
        return jsonify({
            "status": "ok",
            "cliente": cliente_clean,
            "cuotas": cuotas,
            "historial": historial,
            "resumen_historial": {
                "total_prestado": round(tot_prestado_hist, 2),
                "total_abonado": round(tot_abonado_hist, 2),
                "cantidad": len(historial)
            }
        })
    except Exception as e:
        print(f"Error en api_expediente_cliente: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/actualizar_gps_cliente", methods=["POST"])
@dueno_required
def api_actualizar_gps_cliente():
    data = request.get_json(silent=True) or {}
    cid = int(data.get("cliente_id") or 0)
    lat = str(data.get("latitud") or "").strip()
    lon = str(data.get("longitud") or "").strip()
    if not cid or not lat or not lon:
        return jsonify({"status": "error", "message": "Coordenadas inválidas"}), 400
    conn = get_db()
    with conn.cursor() as cursor:
        cursor.execute("UPDATE clientes SET latitud = %s, longitud = %s WHERE id = %s AND empresa_id = %s", (lat, lon, cid, int(session.get("empresa_id") or 0)))
    conn.commit()
    return jsonify({"status": "ok"})

@app.route("/api/consolidado-global")
@dueno_required
def api_consolidado_global():
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, nombre, usuario_cobrador, estado,
                       COALESCE(gps_habilitado, 1) AS gps_habilitado,
                       COALESCE(latitud_actual, '') AS latitud,
                       COALESCE(longitud_actual, '') AS longitud,
                       COALESCE(ultima_ubicacion, '') AS ultima_ubicacion
                FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC
            """, (int(session.get("empresa_id") or 0),))
            rutas_rows = [dict(r) for r in cursor.fetchall()]

            total_cartera_global = Decimal("0.00")
            total_caja_global = Decimal("0.00")
            total_recaudo_hoy_global = Decimal("0.00")
            total_clientes_global = 0
            detalle_rutas = []
            hoy_iso_ec = ahora_local().strftime("%Y-%m-%d")

            for r in rutas_rows:
                rid = int(r["id"])
                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (rid,))
                rca = cursor.fetchone()
                caja_abierta_r = str(dict(rca).get("valor") if rca else "0").strip() == "1"

                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (rid,))
                rj = cursor.fetchone()
                turno_r = str(dict(rj).get("valor") if rj else "").strip()

                cursor.execute("""
                    SELECT
                        COUNT(c.id) AS num_cli,
                        COALESCE(SUM(GREATEST(0, c.monto_total - COALESCE((SELECT SUM(p.valor_pagado) FROM pagos p WHERE p.cliente_id = c.id), 0))), 0) AS cartera
                    FROM clientes c
                    WHERE c.ruta_id = %s AND c.estado = 'Activo'
                """, (rid,))
                row_car = dict(cursor.fetchone() or {})
                num_cli_r = int(row_car.get("num_cli") or 0)
                cartera_r = Decimal(str(row_car.get("cartera") or "0.00"))

                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (rid,))
                rb = cursor.fetchone()
                base_r = Decimal(str(dict(rb).get("valor") or "0")) if rb else Decimal("0.00")

                if turno_r:
                    cursor.execute("""
                        SELECT
                            COALESCE(SUM(CASE
                                WHEN LOWER(TRIM(tipo)) IN ('ingreso', 'entrada', 'inyeccion', 'base', 'abono')
                                 AND NOT (LOWER(TRIM(COALESCE(categoria, ''))) = 'cobranza' AND LOWER(COALESCE(metodo_pago, '')) LIKE '%%transfer%%')
                                THEN monto ELSE 0 END), 0) -
                            COALESCE(SUM(CASE
                                WHEN LOWER(TRIM(tipo)) IN ('egreso', 'gasto', 'retiro', 'salida', 'credito')
                                THEN monto ELSE 0 END), 0) AS neto_movs
                        FROM balance_movimientos
                        WHERE ruta_id = %s AND fecha = %s
                    """, (rid, turno_r))
                else:
                    cursor.execute("""
                        SELECT
                            COALESCE(SUM(CASE
                                WHEN LOWER(TRIM(tipo)) IN ('ingreso', 'entrada', 'inyeccion', 'base', 'abono')
                                 AND NOT (LOWER(TRIM(COALESCE(categoria, ''))) = 'cobranza' AND LOWER(COALESCE(metodo_pago, '')) LIKE '%%transfer%%')
                                THEN monto ELSE 0 END), 0) -
                            COALESCE(SUM(CASE
                                WHEN LOWER(TRIM(tipo)) IN ('egreso', 'gasto', 'retiro', 'salida', 'credito')
                                THEN monto ELSE 0 END), 0) AS neto_movs
                        FROM balance_movimientos
                        WHERE ruta_id = %s AND LEFT(COALESCE(fecha::text, ''), 10) = %s
                    """, (rid, hoy_iso_ec))
                rm = dict(cursor.fetchone() or {})
                caja_r = (base_r + Decimal(str(rm.get("neto_movs") or "0.00"))) if (caja_abierta_r and turno_r) else base_r

                if caja_abierta_r and turno_r:
                    cursor.execute("SELECT COALESCE(SUM(monto), 0) AS tot FROM balance_movimientos WHERE ruta_id = %s AND tipo = 'Entrada' AND categoria = 'Cobranza' AND fecha = %s", (rid, turno_r))
                    rec_hoy_r = Decimal(str((dict(cursor.fetchone() or {})).get("tot") or "0.00"))
                else:
                    rec_hoy_r = Decimal("0.00")

                total_cartera_global += cartera_r
                total_caja_global += caja_r
                total_recaudo_hoy_global += rec_hoy_r
                total_clientes_global += num_cli_r

                detalle_rutas.append({
                    "id": rid,
                    "nombre": r["nombre"],
                    "cobrador": r["usuario_cobrador"],
                    "estado": r["estado"],
                    "clientes_activos": num_cli_r,
                    "cartera_calle": float(cartera_r),
                    "caja_liquida": float(caja_r),
                    "recaudo_hoy": float(rec_hoy_r),
                    "gps_habilitado": int(r["gps_habilitado"] or 1),
                    "latitud": r["latitud"],
                    "longitud": r["longitud"],
                    "ultima_ubicacion": r["ultima_ubicacion"]
                })

            return jsonify({
                "status": "ok",
                "totales": {
                    "rutas_totales": len(rutas_rows),
                    "clientes_activos": total_clientes_global,
                    "cartera_calle": float(total_cartera_global),
                    "caja_liquida": float(total_caja_global),
                    "patrimonio_total": float(total_cartera_global + total_caja_global),
                    "recaudo_hoy": float(total_recaudo_hoy_global)
                },
                "rutas": detalle_rutas
            })
    except Exception as e:
        print(f"Error en api_consolidado_global: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/ping")
def ping_keep_alive():
    return jsonify({"status": "ok"}), 200

@app.route("/seguridad")
@dueno_required
def centro_alertas_seguridad():
    emp_id = int(session.get("empresa_id") or 1)
    hoy_iso = ahora_local().date().isoformat()
    mora_critica = []
    rutas_alerta = []
    gastos_alerta = []
    bloqueados = []

    # Aislamiento por ruta: si viene ?ruta_id=X o entra desde el panel de una ruta, filtra solo esa ruta
    param_ruta = (request.args.get("ruta_id") or "").strip().lower()
    if param_ruta == "todas":
        ruta_filtro = None
    elif param_ruta.isdigit():
        ruta_filtro = int(param_ruta)
    elif "/rutas" not in (request.referrer or "") and session.get("ruta_activa_id"):
        ruta_filtro = int(session.get("ruta_activa_id"))
    else:
        ruta_filtro = None

    nombre_filtro = "Todas las Rutas"
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            if ruta_filtro:
                cursor.execute(
                    "SELECT nombre FROM rutas WHERE id = %s AND COALESCE(empresa_id, 1) = %s",
                    (ruta_filtro, emp_id)
                )
                row_rf = cursor.fetchone()
                if row_rf:
                    nombre_filtro = row_rf["nombre"]
                else:
                    ruta_filtro = None

            filtro_sql = " AND r.id = %s" if ruta_filtro else ""
            params_base = (emp_id, ruta_filtro) if ruta_filtro else (emp_id,)

            # 1. Clientes en Mora Crítica (11+ cuotas vencidas sin pagar)
            cursor.execute(f"""
                SELECT c.id, c.nombre, c.telefono, c.monto_total, COALESCE(r.nombre, 'Ruta General') AS ruta_nombre,
                       COUNT(p.id) AS dias_atraso,
                       GREATEST(0, c.monto_total - COALESCE((SELECT SUM(p2.valor_pagado) FROM pagos p2 WHERE p2.cliente_id = c.id), 0)) AS saldo_real
                FROM clientes c
                JOIN rutas r ON c.ruta_id = r.id
                JOIN pagos p ON p.cliente_id = c.id
                WHERE COALESCE(r.empresa_id, 1) = %s {filtro_sql}
                  AND c.estado = 'Activo' AND p.pagado = 0 AND p.fecha < %s
                GROUP BY c.id, c.nombre, c.telefono, c.monto_total, r.nombre
                HAVING COUNT(p.id) >= 11
                ORDER BY COUNT(p.id) DESC
            """, (*params_base, hoy_iso))
            mora_critica = [dict(row) for row in cursor.fetchall()]

            # 2. Rutas Activas: Caja sin cerrar tras medianoche, Caja Cerrada o Sin Cobros
            cursor.execute(
                f"SELECT id, nombre, usuario_cobrador, estado FROM rutas r WHERE COALESCE(r.empresa_id, 1) = %s {filtro_sql} ORDER BY r.id ASC",
                params_base
            )
            for r in cursor.fetchall():
                rd = dict(r)
                rid = int(rd["id"])
                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (rid,))
                rca = cursor.fetchone()
                val_ca = (dict(rca).get("valor", "0") if rca else "0")
                abierta = str(val_ca).strip() == "1"

                cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (rid,))
                rfj = cursor.fetchone()
                jornada_r = str(dict(rfj).get("valor", hoy_iso) if rfj else hoy_iso).strip()[:10]

                cursor.execute("SELECT valor FROM configuracion WHERE llave = %s AND ruta_id = %s", (f"cierre_caja_{jornada_r}", rid))
                rcie = cursor.fetchone()
                cerrada_jornada = str(dict(rcie).get("valor", "") if rcie else "").strip().lower() == "cerrada"

                sin_cerrar_medianoche = (abierta and jornada_r < hoy_iso and not cerrada_jornada)

                cursor.execute("SELECT COALESCE(SUM(monto), 0) AS tot FROM balance_movimientos WHERE ruta_id = %s AND tipo = 'Entrada' AND categoria = 'Cobranza' AND LEFT(COALESCE(fecha::text, ''), 10) = %s", (rid, jornada_r))
                rec = cursor.fetchone()
                val_tot = (dict(rec).get("tot", 0) if rec else 0)
                recaudo_r = float(val_tot or 0)

                if sin_cerrar_medianoche or not abierta or recaudo_r == 0:
                    rutas_alerta.append({
                        "nombre": rd["nombre"],
                        "cobrador": rd["usuario_cobrador"] or "Sin asignar",
                        "abierta": abierta,
                        "sin_cerrar": sin_cerrar_medianoche,
                        "jornada": jornada_r,
                        "recaudo": recaudo_r
                    })

            # 3. Gastos / Egresos Relevantes de la Jornada Activa (>= $20.00)
            cursor.execute(f"""
                SELECT b.id, b.concepto, b.monto, b.fecha, COALESCE(r.nombre, 'Ruta General') AS ruta_nombre
                FROM balance_movimientos b
                JOIN rutas r ON b.ruta_id = r.id
                WHERE COALESCE(r.empresa_id, 1) = %s {filtro_sql}
                  AND LOWER(TRIM(b.tipo)) IN ('egreso', 'gasto', 'retiro', 'salida')
                  AND b.fecha >= (CURRENT_DATE - INTERVAL '1 day')::text
                  AND b.monto >= 20
                  AND LOWER(COALESCE(b.concepto, '')) NOT LIKE '%%crédito%%'
                  AND LOWER(COALESCE(b.concepto, '')) NOT LIKE '%%credito%%'
                  AND LOWER(COALESCE(b.categoria, '')) NOT LIKE '%%crédito%%'
                  AND LOWER(COALESCE(b.categoria, '')) NOT LIKE '%%credito%%'
                ORDER BY b.fecha DESC, b.monto DESC
            """, params_base)
            gastos_alerta = [dict(row) for row in cursor.fetchall()]

            # 4. Clientes Bloqueados / Lista Negra
            cursor.execute(f"""
                SELECT c.id, c.nombre, c.identificacion, COALESCE(r.nombre, 'Ruta General') AS ruta_nombre,
                       GREATEST(0, c.monto_total - COALESCE((SELECT SUM(p2.valor_pagado) FROM pagos p2 WHERE p2.cliente_id = c.id), 0)) AS saldo_real
                FROM clientes c
                JOIN rutas r ON c.ruta_id = r.id
                WHERE COALESCE(r.empresa_id, 1) = %s {filtro_sql}
                  AND LOWER(TRIM(COALESCE(c.estado, ''))) IN ('bloqueado', 'lista negra', 'incobrable', 'inactivo')
                ORDER BY c.id DESC LIMIT 30
            """, params_base)
            bloqueados = [dict(row) for row in cursor.fetchall()]

    except Exception as e:
        print(f"Error en centro_alertas_seguridad: {e}")

    total_alertas = len(mora_critica) + len(rutas_alerta) + len(gastos_alerta) + len(bloqueados)
    url_volver = "/" if ruta_filtro else "/rutas"
    btn_scope = (
        '<a href="/seguridad?ruta_id=todas" style="background:rgba(255,255,255,0.14); color:#fff; text-decoration:none; padding:8px 10px; border-radius:10px; font-size:11.5px; font-weight:700;">Ver Todas</a>'
        if ruta_filtro else ""
    )

    html_mora = "".join([
        f"""<div style="display:flex; justify-content:space-between; align-items:center; padding:10px; border-bottom:1px solid #f1f5f9;">
            <div>
                <div style="font-weight:800; color:#0f172a; font-size:13px;">{m['nombre']}</div>
                <div style="font-size:11px; color:#64748b;">{m['ruta_nombre']} • Tel: {m['telefono'] or 'N/A'}</div>
            </div>
            <div style="text-align:right;">
                <span style="background:#fef2f2; color:#dc2626; border:1px solid #fecaca; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:900;">{m['dias_atraso']} días mora</span>
                <div style="font-weight:900; color:#0f172a; font-size:12.5px; margin-top:3px;">${float(m['saldo_real']):.2f}</div>
            </div>
        </div>""" for m in mora_critica
    ]) or '<div style="padding:14px; text-align:center; color:#16a34a; font-size:12px; font-weight:700;">Sin clientes en mora crítica (11+ días).</div>'

    html_rutas = "".join([
        f"""<div style="display:flex; justify-content:space-between; align-items:center; padding:10px; border-bottom:1px solid #f1f5f9;">
            <div>
                <div style="font-weight:800; color:#0f172a; font-size:13px;">{ra['nombre']}</div>
                <div style="font-size:11px; color:#64748b;">Cobrador: {ra['cobrador']}</div>
            </div>
            <div style="text-align:right;">
                <span style="background:{'#fef2f2' if (ra.get('sin_cerrar') or not ra['abierta']) else '#fffbeb'}; color:{'#dc2626' if (ra.get('sin_cerrar') or not ra['abierta']) else '#d97706'}; border:1px solid {'#fecaca' if (ra.get('sin_cerrar') or not ra['abierta']) else '#fde68a'}; padding:3px 8px; border-radius:999px; font-size:10.5px; font-weight:800;">
                    {'¡Caja sin cerrar!' if ra.get('sin_cerrar') else ('Sin cobros hoy ($0.00)' if ra['abierta'] else 'Caja Cerrada')}
                </span>
            </div>
        </div>""" for ra in rutas_alerta
    ]) or '<div style="padding:14px; text-align:center; color:#16a34a; font-size:12px; font-weight:700;">Todas las rutas están activas y recaudando.</div>'

    html_gastos = "".join([
        f"""<div style="display:flex; justify-content:space-between; align-items:center; padding:10px; border-bottom:1px solid #f1f5f9;">
            <div>
                <div style="font-weight:800; color:#0f172a; font-size:12.5px;">{g['concepto']}</div>
                <div style="font-size:11px; color:#64748b;">{g['ruta_nombre']} • {g['fecha']}</div>
            </div>
            <div style="font-weight:900; color:#dc2626; font-size:13px;">-${float(g['monto']):.2f}</div>
        </div>""" for g in gastos_alerta
    ]) or '<div style="padding:14px; text-align:center; color:#64748b; font-size:12px; font-weight:600;">No se registran egresos elevados hoy.</div>'

    html_bloq = "".join([
        f"""<div style="display:flex; justify-content:space-between; align-items:center; padding:10px; border-bottom:1px solid #f1f5f9;">
            <div>
                <div style="font-weight:800; color:#0f172a; font-size:12.5px;">{b['nombre']}</div>
                <div style="font-size:11px; color:#64748b;">CI: {b['identificacion'] or 'N/A'} • {b['ruta_nombre']}</div>
            </div>
            <div style="font-weight:800; color:#475569; font-size:12px;">${float(b['saldo_real']):.2f}</div>
        </div>""" for b in bloqueados
    ]) or '<div style="padding:14px; text-align:center; color:#64748b; font-size:12px; font-weight:600;">Sin cuentas bloqueadas o en lista negra.</div>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AVANTA MASTER • Alertas de Seguridad</title>
    <style>
        body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:#f1f5f9; color:#0f172a; }}
        .wrap {{ max-width:560px; margin:0 auto; padding:14px; }}
        .top {{ background:linear-gradient(135deg,#0f2b5c,#1e3a8a); color:#fff; border-radius:18px; padding:16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; gap:10px; }}
        .card {{ background:#fff; border-radius:16px; border:1px solid #e2e8f0; margin-bottom:12px; overflow:hidden; box-shadow:0 2px 8px rgba(15,23,42,0.04); }}
        .card-h {{ padding:12px 14px; font-weight:900; font-size:12px; text-transform:uppercase; letter-spacing:0.4px; border-bottom:1px solid #f1f5f9; display:flex; justify-content:space-between; align-items:center; }}
        @media (min-width: 960px) {{ body {{ padding: 24px 36px 50px 36px; }} .wrap {{ max-width: 1320px; }} }}
    </style>
</head>
<body>
<div class="wrap">
    <div class="top">
        <div>
            <div style="font-size:16px; font-weight:900;">Centro de Alertas • {nombre_filtro}</div>
            <div style="font-size:11.5px; color:#bae6fd; margin-top:2px;">Auditoría automática en tiempo real • {total_alertas} alertas</div>
        </div>
        <div style="display:flex; gap:8px; align-items:center;">
            {btn_scope}
            <a href="{url_volver}" style="background:rgba(255,255,255,0.18); color:#fff; text-decoration:none; padding:8px 12px; border-radius:10px; font-size:12px; font-weight:800;">← Panel</a>
        </div>
    </div>

    <div class="card">
        <div class="card-h" style="color:#dc2626; background:#fef2f2;">
            <span>1. Mora Crítica (11+ Días en Rojo)</span>
            <span>{len(mora_critica)}</span>
        </div>
        {html_mora}
    </div>

    <div class="card">
        <div class="card-h" style="color:#d97706; background:#fffbeb;">
            <span>2. Rutas Cerradas o Sin Actividad Hoy</span>
            <span>{len(rutas_alerta)}</span>
        </div>
        {html_rutas}
    </div>

    <div class="card">
        <div class="card-h" style="color:#0f2b5c; background:#f8fafc;">
            <span>3. Egresos y Gastos Relevantes Hoy</span>
            <span>{len(gastos_alerta)}</span>
        </div>
        {html_gastos}
    </div>

    <div class="card">
        <div class="card-h" style="color:#334155; background:#f8fafc;">
            <span>4. Cuentas Bloqueadas / Lista Negra</span>
            <span>{len(bloqueados)}</span>
        </div>
        {html_bloq}
    </div>
</div>
</body>
</html>"""

@app.route("/oficina")
@rol_permitido("secretaria")
def panel_caja_oficina():
    emp_id = int(session.get("empresa_id") or 1)
    mon = session.get("moneda_simbolo", "$")
    conn = get_db()
    movs = []
    rutas = []
    ingresos = Decimal("0.00")
    egresos = Decimal("0.00")
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, nombre FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC", (emp_id,))
            rutas = [dict(r) for r in cursor.fetchall()]

            cursor.execute("""
                SELECT o.*, COALESCE(r.nombre, '') AS ruta_nombre
                FROM oficina_movimientos o
                LEFT JOIN rutas r ON o.ruta_id = r.id
                WHERE o.empresa_id = %s
                ORDER BY o.id DESC LIMIT 80
            """, (emp_id,))
            movs = [dict(m) for m in cursor.fetchall()]

            cursor.execute("""
                SELECT
                    COALESCE(SUM(CASE WHEN tipo = 'Ingreso' THEN monto ELSE 0 END), 0) AS tot_ing,
                    COALESCE(SUM(CASE WHEN tipo = 'Egreso' THEN monto ELSE 0 END), 0) AS tot_egr
                FROM oficina_movimientos
                WHERE empresa_id = %s
            """, (emp_id,))
            res_tot = dict(cursor.fetchone() or {})
            ingresos = Decimal(str(res_tot.get("tot_ing") or "0.00"))
            egresos = Decimal(str(res_tot.get("tot_egr") or "0.00"))
    except Exception as e:
        print(f"Error en panel_caja_oficina: {e}")

    saldo_oficina = ingresos - egresos
    opts_rutas = '<option value="">Ninguna (Movimiento propio de Oficina)</option>' + "".join(
        [f'<option value="{r["id"]}">{r["nombre"]}</option>' for r in rutas]
    )

    filas_html = ""
    for m in movs:
        es_ing = (m["tipo"] == "Ingreso")
        color_m = "#16a34a" if es_ing else "#dc2626"
        signo = "+" if es_ing else "-"
        ruta_tag = f' • {m["ruta_nombre"]}' if m.get("ruta_nombre") else ""
        filas_html += f"""
        <div style="display:flex; justify-content:space-between; align-items:center; padding:11px 12px; border-bottom:1px solid #f1f5f9; gap:8px;">
            <div style="min-width:0;">
                <div style="font-size:13px; font-weight:800; color:#0f172a;">{m['categoria']}</div>
                <div style="font-size:11px; color:#64748b; margin-top:2px;">{m['concepto'] or 'Sin detalle'}{ruta_tag} • {m['fecha']}</div>
            </div>
            <div style="display:flex; align-items:center; gap:8px; flex-shrink:0;">
                <span style="font-size:13.5px; font-weight:900; color:{color_m};">{signo}{mon}{float(m['monto']):,.2f}</span>
                <form action="/oficina/anular/{m['id']}" method="POST" style="margin:0;">
                    <button type="submit" style="background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:6px; padding:3px 7px; font-size:10px; font-weight:800; cursor:pointer;">✕</button>
                </form>
            </div>
        </div>"""

    if not filas_html:
        filas_html = '<div style="padding:24px; text-align:center; color:#94a3b8; font-size:12.5px; font-weight:600;">Aún no hay movimientos registrados en Caja de Oficina.</div>'

    saldo_fmt = f"-{mon}{abs(float(saldo_oficina)):,.2f}" if saldo_oficina < 0 else f"{mon}{float(saldo_oficina):,.2f}"

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Caja de Oficina</title>
    <style>
        * {{ box-sizing:border-box; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; padding:0; }}
        body {{ background:#f1f5f9; color:#0f172a; padding:14px 14px 40px 14px; }}
        .wrap {{ max-width:580px; margin:0 auto; }}
        .top {{ background:linear-gradient(135deg,#0b1f44,#0f2b5c,#1e3a8a); color:#fff; border-radius:18px; padding:16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; }}
        .card {{ background:#fff; border-radius:16px; border:1px solid #e2e8f0; padding:15px; margin-bottom:12px; box-shadow:0 2px 8px rgba(15,23,42,0.04); }}
        .lbl {{ font-size:10.5px; font-weight:800; color:#64748b; text-transform:uppercase; letter-spacing:0.4px; display:block; margin-bottom:4px; }}
        input, select {{ width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13.5px; font-weight:700; color:#0f172a; margin-bottom:10px; background:#fff; }}
        @media (min-width: 960px) {{ body {{ padding: 24px 36px 50px 36px; }} .wrap {{ max-width: 1320px; }} }}
    </style>
</head>
<body>
<div class="wrap">
    <div class="top">
        <div>
            <div style="font-size:16px; font-weight:900;">Caja de Oficina (Bóveda)</div>
            <div style="font-size:11px; color:#bae6fd; margin-top:2px;">Control central separado de las rutas</div>
        </div>
        <a href="/rutas" style="background:rgba(255,255,255,0.18); color:#fff; text-decoration:none; padding:8px 12px; border-radius:10px; font-size:12px; font-weight:800;">← Rutas</a>
    </div>

    <div class="card" style="border-left:4px solid #0f2b5c;">
        <div class="lbl">Saldo Disponible en Oficina</div>
        <div style="font-size:26px; font-weight:900; color:{'#0f2b5c' if saldo_oficina >= 0 else '#dc2626'}; margin:2px 0 10px 0;">{saldo_fmt}</div>
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
            <div style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:10px; padding:9px;">
                <div class="lbl" style="color:#15803d;">Total Entradas</div>
                <div style="font-size:15px; font-weight:900; color:#16a34a;">+{mon}{float(ingresos):,.2f}</div>
            </div>
            <div style="background:#fef2f2; border:1px solid #fecaca; border-radius:10px; padding:9px;">
                <div class="lbl" style="color:#b91c1c;">Total Salidas</div>
                <div style="font-size:15px; font-weight:900; color:#dc2626;">-{mon}{float(egresos):,.2f}</div>
            </div>
        </div>
    </div>

    <div class="card">
        <div style="font-size:13.5px; font-weight:900; color:#0f2b5c; margin-bottom:10px;">Registrar Movimiento de Oficina</div>
        <form action="/oficina/guardar" method="POST">
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                <div>
                    <label class="lbl">Tipo</label>
                    <select name="tipo" required>
                        <option value="Ingreso">Ingreso a Oficina (+)</option>
                        <option value="Egreso">Salida de Oficina (-)</option>
                    </select>
                </div>
                <div>
                    <label class="lbl">Monto ({mon})</label>
                    <input type="number" step="0.01" min="0.01" name="monto" required placeholder="0.00">
                </div>
            </div>
            <label class="lbl">Categoría</label>
            <select name="categoria" required>
                <option value="Recogida de Ruta">Recogida de Cierre de Ruta</option>
                <option value="Entrega Base a Ruta">Entrega de Base / Capital a Ruta</option>
                <option value="Aporte de Socio">Aporte de Capital / Socio</option>
                <option value="Retiro de Utilidades">Retiro de Utilidades</option>
                <option value="Gasto Administrativo">Gasto Administrativo (Arriendo, Luz, Internet)</option>
                <option value="Pago de Nómina">Pago de Salarios / Comisiones</option>
                <option value="Otro">Otro Movimiento</option>
            </select>
            <label class="lbl">Vincular con Ruta (Opcional)</label>
            <select name="ruta_id">{opts_rutas}</select>
            <label class="lbl">Concepto / Detalle</label>
            <input type="text" name="concepto" placeholder="Ej. Cierre recibido de Ruta 01 / Pago arriendo">
            <button type="submit" style="width:100%; padding:12px; background:#0f2b5c; color:#fff; border:none; border-radius:11px; font-weight:800; font-size:13.5px; cursor:pointer;">Guardar en Bóveda</button>
        </form>
    </div>

    <div class="card" style="padding:0; overflow:hidden;">
        <div style="padding:12px 14px; font-size:12px; font-weight:900; color:#0f2b5c; background:#f8fafc; border-bottom:1px solid #e2e8f0; text-transform:uppercase;">
            Historial de Bóveda ({len(movs)})
        </div>
        {filas_html}
    </div>
</div>
</body>
</html>"""

@app.route("/oficina/guardar", methods=["POST"])
@rol_permitido("secretaria")
def guardar_mov_oficina():
    emp_id = int(session.get("empresa_id") or 1)
    tipo = "Egreso" if str(request.form.get("tipo") or "").strip() == "Egreso" else "Ingreso"
    categoria = str(request.form.get("categoria") or "Otro").strip()
    concepto = str(request.form.get("concepto") or "").strip()
    monto = Decimal(str(request.form.get("monto") or "0")).quantize(Decimal("0.01"))
    ruta_raw = str(request.form.get("ruta_id") or "").strip()
    ruta_id = int(ruta_raw) if ruta_raw.isdigit() else None
    fecha_str = ahora_local().strftime("%Y-%m-%d %H:%M")

    if monto > 0:
        conn = get_db()
        try:
            with conn.cursor() as cursor:
                # 1. Guardar el movimiento en la Bóveda (Oficina)
                cursor.execute("""
                    INSERT INTO oficina_movimientos (empresa_id, tipo, categoria, concepto, monto, ruta_id, fecha)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (emp_id, tipo, categoria, concepto, monto, ruta_id, fecha_str))

                # 2. Si se vinculó con una ruta, reflejar automáticamente en la caja de esa ruta
                if ruta_id:
                    # Ingreso a Bóveda = Salida de la ruta | Salida de Bóveda = Entrada a la ruta
                    es_salida_ruta = (tipo == "Ingreso")
                    tipo_ruta = "Salida" if es_salida_ruta else "Entrada"
                    cat_ruta = "Retiro a Bóveda" if es_salida_ruta else "Inyección desde Bóveda"
                    conc_ruta = concepto or (f"{categoria} (Bóveda Oficina)")

                    cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (ruta_id,))
                    rca = cursor.fetchone()
                    caja_abierta = str(dict(rca).get("valor") if rca else "0").strip() == "1"

                    cursor.execute("SELECT valor FROM configuracion WHERE llave = 'fecha_jornada_activa' AND ruta_id = %s", (ruta_id,))
                    row_fa = cursor.fetchone()
                    fecha_jornada = str(dict(row_fa).get("valor") if row_fa else "").strip()

                    if caja_abierta and fecha_jornada:
                        cursor.execute("""
                            INSERT INTO balance_movimientos (tipo, categoria, concepto, monto, fecha, ruta_id, empresa_id)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """, (tipo_ruta, cat_ruta, conc_ruta, monto, fecha_jornada, ruta_id, emp_id))
                    else:
                        cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (ruta_id,))
                        rb = cursor.fetchone()
                        base_actual = Decimal(str(dict(rb).get("valor") or "0").strip() or "0") if rb else Decimal("0.00")
                        nueva_base = (base_actual - monto) if es_salida_ruta else (base_actual + monto)

                        cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = 'caja_base'", (ruta_id,))
                        cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_base', %s, %s)", (f"{nueva_base:.2f}", ruta_id))

                        fecha_auditoria = ahora_local().strftime("%Y-%m-%d_%H%M%S")
                        cursor.execute("""
                            INSERT INTO balance_movimientos (tipo, categoria, concepto, monto, fecha, ruta_id, empresa_id)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """, (tipo_ruta, cat_ruta, conc_ruta, monto, fecha_auditoria, ruta_id, emp_id))
            conn.commit()
        except Exception as e:
            print(f"Error al guardar movimiento de oficina: {e}")
            conn.rollback()
    return redirect("/oficina")

@app.route("/oficina/anular/<int:mov_id>", methods=["POST"])
@rol_permitido("secretaria")
def anular_mov_oficina(mov_id):
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT tipo, monto, ruta_id FROM oficina_movimientos WHERE id = %s AND empresa_id = %s",
                (mov_id, emp_id)
            )
            mov = cursor.fetchone()
            if mov:
                dm = dict(mov)
                tipo_of = str(dm.get("tipo") or "")
                monto_of = Decimal(str(dm.get("monto") or "0")).quantize(Decimal("0.01"))
                ruta_id = dm.get("ruta_id")

                cursor.execute("DELETE FROM oficina_movimientos WHERE id = %s AND empresa_id = %s", (mov_id, emp_id))

                if ruta_id and monto_of > 0:
                    es_salida_ruta = (tipo_of == "Ingreso")
                    cat_ruta = "Retiro a Bóveda" if es_salida_ruta else "Inyección desde Bóveda"

                    cursor.execute("""
                        DELETE FROM balance_movimientos
                        WHERE id IN (
                            SELECT id FROM balance_movimientos
                            WHERE ruta_id = %s AND COALESCE(empresa_id, 1) = %s
                              AND categoria = %s AND monto = %s
                            ORDER BY id DESC LIMIT 1
                        )
                    """, (ruta_id, emp_id, cat_ruta, monto_of))

                    cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_autorizada' AND ruta_id = %s", (ruta_id,))
                    rca = cursor.fetchone()
                    caja_abierta = str(dict(rca).get("valor") if rca else "0").strip() == "1"

                    if not caja_abierta:
                        cursor.execute("SELECT valor FROM configuracion WHERE llave = 'caja_base' AND ruta_id = %s LIMIT 1", (ruta_id,))
                        rb = cursor.fetchone()
                        base_actual = Decimal(str(dict(rb).get("valor") or "0").strip() or "0") if rb else Decimal("0.00")
                        # Si se anuló un Retiro a Bóveda, se devuelve a caja_base; si era Inyección, se resta
                        nueva_base = (base_actual + monto_of) if es_salida_ruta else (base_actual - monto_of)
                        cursor.execute("DELETE FROM configuracion WHERE ruta_id = %s AND llave = 'caja_base'", (ruta_id,))
                        cursor.execute("INSERT INTO configuracion (llave, valor, ruta_id) VALUES ('caja_base', %s, %s)", (f"{nueva_base:.2f}", ruta_id))
        conn.commit()
    except Exception as e:
        print(f"Error al anular movimiento de oficina: {e}")
        conn.rollback()
    return redirect("/oficina")

@app.route("/nomina")
@rol_permitido("secretaria")
def panel_nomina_empleados():
    emp_id = int(session.get("empresa_id") or 1)
    mon = session.get("moneda_simbolo", "$")
    conn = get_db()
    rutas = []
    movs = []
    resumen_cobradores = {}
    tot_ahorro_global = Decimal("0.00")
    tot_prestamo_global = Decimal("0.00")
    tot_salarios_global = Decimal("0.00")

    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, nombre, usuario_cobrador FROM rutas WHERE COALESCE(empresa_id, 1) = %s ORDER BY id ASC", (emp_id,))
            rutas = [dict(r) for r in cursor.fetchall()]

            cursor.execute("""
                SELECT * FROM empleados_movimientos
                WHERE empresa_id = %s
                ORDER BY id DESC LIMIT 100
            """, (emp_id,))
            movs = [dict(m) for m in cursor.fetchall()]

            cursor.execute("""
                SELECT cobrador_nombre, tipo, COALESCE(SUM(monto), 0) AS total
                FROM empleados_movimientos
                WHERE empresa_id = %s
                GROUP BY cobrador_nombre, tipo
            """, (emp_id,))
            for row in cursor.fetchall():
                d = dict(row)
                nom = d["cobrador_nombre"]
                tipo = d["tipo"]
                val = Decimal(str(d["total"] or "0"))
                if nom not in resumen_cobradores:
                    resumen_cobradores[nom] = {"ahorro": Decimal("0.00"), "prestamo": Decimal("0.00"), "salarios": Decimal("0.00")}
                if tipo == "Ahorro (+)":
                    resumen_cobradores[nom]["ahorro"] += val
                    tot_ahorro_global += val
                elif tipo == "Retiro Ahorro (-)":
                    resumen_cobradores[nom]["ahorro"] -= val
                    tot_ahorro_global -= val
                elif tipo == "Préstamo (+)":
                    resumen_cobradores[nom]["prestamo"] += val
                    tot_prestamo_global += val
                elif tipo == "Abono Préstamo (-)":
                    resumen_cobradores[nom]["prestamo"] -= val
                    tot_prestamo_global -= val
                elif tipo == "Salario / Comisión":
                    resumen_cobradores[nom]["salarios"] += val
                    tot_salarios_global += val
    except Exception as e:
        print(f"Error en panel_nomina_empleados: {e}")

    opts_cobradores = ""
    for r in rutas:
        etiqueta = f"{r['nombre']} ({r['usuario_cobrador'] or 'Sin usuario'})"
        opts_cobradores += f'<option value="{r["id"]}|{etiqueta}">{etiqueta}</option>'
    opts_cobradores += '<option value="0|Personal Administrativo / Oficina">Personal Administrativo / Oficina</option>'

    tarjetas_resumen = ""
    for nom, datos in resumen_cobradores.items():
        ah = max(Decimal("0.00"), datos["ahorro"])
        pr = max(Decimal("0.00"), datos["prestamo"])
        sa = datos["salarios"]
        tarjetas_resumen += f"""
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:12px; padding:11px 12px; margin-bottom:8px;">
            <div style="font-size:13px; font-weight:900; color:#0f2b5c; margin-bottom:6px;">{nom}</div>
            <div style="display:grid; grid-template-columns:1fr 1fr 1fr; gap:6px; text-align:center;">
                <div style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:8px; padding:6px;">
                    <div style="font-size:9.5px; font-weight:800; color:#15803d;">AHORRO</div>
                    <div style="font-size:12.5px; font-weight:900; color:#16a34a;">{mon}{float(ah):,.2f}</div>
                </div>
                <div style="background:#fef2f2; border:1px solid #fecaca; border-radius:8px; padding:6px;">
                    <div style="font-size:9.5px; font-weight:800; color:#b91c1c;">PRÉSTAMO</div>
                    <div style="font-size:12.5px; font-weight:900; color:#dc2626;">{mon}{float(pr):,.2f}</div>
                </div>
                <div style="background:#eff6ff; border:1px solid #bfdbfe; border-radius:8px; padding:6px;">
                    <div style="font-size:9.5px; font-weight:800; color:#1d4ed8;">PAGADO</div>
                    <div style="font-size:12.5px; font-weight:900; color:#0f2b5c;">{mon}{float(sa):,.2f}</div>
                </div>
            </div>
        </div>"""
    if not tarjetas_resumen:
        tarjetas_resumen = '<div style="padding:14px; text-align:center; color:#94a3b8; font-size:12px; font-weight:600;">Sin saldos de empleados registrados aún.</div>'

    filas_html = ""
    for m in movs:
        t = m["tipo"]
        col = "#16a34a" if t in ("Ahorro (+)", "Abono Préstamo (-)") else ("#dc2626" if t in ("Préstamo (+)", "Retiro Ahorro (-)") else "#0f2b5c")
        filas_html += f"""
        <div style="display:flex; justify-content:space-between; align-items:center; padding:11px 12px; border-bottom:1px solid #f1f5f9; gap:8px;">
            <div style="min-width:0;">
                <div style="font-size:12.5px; font-weight:800; color:#0f172a;">{m['cobrador_nombre']}</div>
                <div style="font-size:11px; color:#64748b; margin-top:2px;"><b>{t}</b> • {m['concepto'] or 'Sin detalle'} • {m['fecha']}</div>
            </div>
            <div style="display:flex; align-items:center; gap:8px; flex-shrink:0;">
                <span style="font-size:13px; font-weight:900; color:{col};">{mon}{float(m['monto']):,.2f}</span>
                <form action="/nomina/anular/{m['id']}" method="POST" style="margin:0;">
                    <button type="submit" style="background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:6px; padding:3px 7px; font-size:10px; font-weight:800; cursor:pointer;">✕</button>
                </form>
            </div>
        </div>"""
    if not filas_html:
        filas_html = '<div style="padding:22px; text-align:center; color:#94a3b8; font-size:12px; font-weight:600;">No hay movimientos de nómina registrados.</div>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Nómina y Ahorros</title>
    <style>
        * {{ box-sizing:border-box; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; padding:0; }}
        body {{ background:#f1f5f9; color:#0f172a; padding:14px 14px 40px 14px; }}
        .wrap {{ max-width:580px; margin:0 auto; }}
        .top {{ background:linear-gradient(135deg,#0b1f44,#0f2b5c,#4c1d95); color:#fff; border-radius:18px; padding:16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; }}
        .card {{ background:#fff; border-radius:16px; border:1px solid #e2e8f0; padding:15px; margin-bottom:12px; box-shadow:0 2px 8px rgba(15,23,42,0.04); }}
        .lbl {{ font-size:10.5px; font-weight:800; color:#64748b; text-transform:uppercase; letter-spacing:0.4px; display:block; margin-bottom:4px; }}
        input, select {{ width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13.5px; font-weight:700; color:#0f172a; margin-bottom:10px; background:#fff; }}
        @media (min-width: 960px) {{ body {{ padding: 24px 36px 50px 36px; }} .wrap {{ max-width: 1320px; }} }}
    </style>
</head>
<body>
<div class="wrap">
    <div class="top">
        <div>
            <div style="font-size:16px; font-weight:900;">Nómina, Préstamos y Ahorros</div>
            <div style="font-size:11px; color:#ddd6fe; margin-top:2px;">Control de cobradores, comisiones y garantías</div>
        </div>
        <a href="/rutas" style="background:rgba(255,255,255,0.18); color:#fff; text-decoration:none; padding:8px 12px; border-radius:10px; font-size:12px; font-weight:800;">← Rutas</a>
    </div>

    <div style="display:grid; grid-template-columns:1fr 1fr 1fr; gap:8px; margin-bottom:12px;">
        <div class="card" style="margin-bottom:0; padding:11px; text-align:center; border-top:3px solid #16a34a;">
            <div class="lbl" style="font-size:9.5px;">Ahorros Fondo</div>
            <div style="font-size:15px; font-weight:900; color:#16a34a;">{mon}{float(max(Decimal('0'), tot_ahorro_global)):,.2f}</div>
        </div>
        <div class="card" style="margin-bottom:0; padding:11px; text-align:center; border-top:3px solid #dc2626;">
            <div class="lbl" style="font-size:9.5px;">Préstamos Emp.</div>
            <div style="font-size:15px; font-weight:900; color:#dc2626;">{mon}{float(max(Decimal('0'), tot_prestamo_global)):,.2f}</div>
        </div>
        <div class="card" style="margin-bottom:0; padding:11px; text-align:center; border-top:3px solid #0f2b5c;">
            <div class="lbl" style="font-size:9.5px;">Salarios Pag.</div>
            <div style="font-size:15px; font-weight:900; color:#0f2b5c;">{mon}{float(tot_salarios_global):,.2f}</div>
        </div>
    </div>

    <div class="card">
        <div style="font-size:13.5px; font-weight:900; color:#0f2b5c; margin-bottom:10px;">Registrar Movimiento de Personal</div>
        <form action="/nomina/guardar" method="POST">
            <label class="lbl">Cobrador / Empleado</label>
            <select name="cobrador_sel" required>{opts_cobradores}</select>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                <div>
                    <label class="lbl">Tipo de Operación</label>
                    <select name="tipo" required>
                        <option value="Salario / Comisión">Pago Salario / Comisión</option>
                        <option value="Ahorro (+)">Abonar a Ahorro (+)</option>
                        <option value="Retiro Ahorro (-)">Descontar / Retirar Ahorro (-)</option>
                        <option value="Préstamo (+)">Préstamo a Empleado (+)</option>
                        <option value="Abono Préstamo (-)">Abono a Préstamo (-)</option>
                    </select>
                </div>
                <div>
                    <label class="lbl">Monto ({mon})</label>
                    <input type="number" step="0.01" min="0.01" name="monto" required placeholder="0.00">
                </div>
            </div>
            <label class="lbl">Concepto / Observación</label>
            <input type="text" name="concepto" placeholder="Ej. Comisión semanal / Retención de garantía">
            <button type="submit" style="width:100%; padding:12px; background:#0f2b5c; color:#fff; border:none; border-radius:11px; font-weight:800; font-size:13.5px; cursor:pointer;">Registrar Operación</button>
        </form>
    </div>

    <div class="card">
        <div style="font-size:12px; font-weight:900; color:#0f2b5c; text-transform:uppercase; margin-bottom:10px;">Estado por Cobrador</div>
        {tarjetas_resumen}
    </div>

    <div class="card" style="padding:0; overflow:hidden;">
        <div style="padding:12px 14px; font-size:12px; font-weight:900; color:#0f2b5c; background:#f8fafc; border-bottom:1px solid #e2e8f0; text-transform:uppercase;">
            Historial de Nómina ({len(movs)})
        </div>
        {filas_html}
    </div>
</div>
</body>
</html>"""


@app.route("/nomina/guardar", methods=["POST"])
@rol_permitido("secretaria")
def guardar_mov_nomina():
    emp_id = int(session.get("empresa_id") or 1)
    sel = str(request.form.get("cobrador_sel") or "0|Personal").split("|", 1)
    ruta_id = int(sel[0]) if sel[0].isdigit() and int(sel[0]) > 0 else None
    cobrador_nombre = sel[1].strip() if len(sel) > 1 else "Personal"
    tipo = str(request.form.get("tipo") or "Salario / Comisión").strip()
    concepto = str(request.form.get("concepto") or "").strip()
    monto = Decimal(str(request.form.get("monto") or "0"))
    fecha_str = ahora_local().strftime("%Y-%m-%d %H:%M")

    if monto > 0:
        conn = get_db()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO empleados_movimientos (empresa_id, ruta_id, cobrador_nombre, tipo, concepto, monto, fecha)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (emp_id, ruta_id, cobrador_nombre, tipo, concepto, monto, fecha_str))
            conn.commit()
        except Exception as e:
            print(f"Error al guardar movimiento nomina: {e}")
            conn.rollback()
    return redirect("/nomina")


@app.route("/nomina/anular/<int:mov_id>", methods=["POST"])
@rol_permitido("secretaria")
def anular_mov_nomina(mov_id):
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM empleados_movimientos WHERE id = %s AND empresa_id = %s", (mov_id, emp_id))
        conn.commit()
    except Exception as e:
        print(f"Error al anular movimiento nomina: {e}")
        conn.rollback()
    return redirect("/nomina")

@app.route("/subusuarios")
@solo_dueno_required
def panel_subusuarios():
    emp_id = int(session.get("empresa_id") or 1)
    err = request.args.get("err", "")
    ok = request.args.get("ok", "")
    conn = get_db()
    lista = []
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, nombre, usuario, rol, estado, fecha_creacion FROM subusuarios WHERE empresa_id = %s ORDER BY id DESC", (emp_id,))
            lista = [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        print(f"Error en panel_subusuarios: {e}")

    aviso = ""
    if ok == "creado":
        aviso = '<div style="background:#dcfce7; color:#15803d; border:1px solid #86efac; padding:10px 12px; border-radius:10px; font-size:12px; font-weight:800; margin-bottom:12px;">✓ Usuario creado correctamente. Ya puede ingresar al panel.</div>'
    elif err == "duplicado":
        aviso = '<div style="background:#fef2f2; color:#dc2626; border:1px solid #fecaca; padding:10px 12px; border-radius:10px; font-size:12px; font-weight:800; margin-bottom:12px;">⚠ Ese nombre de usuario ya está en uso. Elige otro.</div>'
    elif err == "clave":
        aviso = '<div style="background:#fef2f2; color:#dc2626; border:1px solid #fecaca; padding:10px 12px; border-radius:10px; font-size:12px; font-weight:800; margin-bottom:12px;">⚠ La contraseña debe tener mínimo 4 caracteres.</div>'

    filas_html = ""
    for s in lista:
        activo = (str(s["estado"]).lower() == "activa")
        badge = '<span style="background:#dcfce7; color:#15803d; font-size:10px; font-weight:900; padding:2px 7px; border-radius:6px;">ACTIVO</span>' if activo else '<span style="background:#fee2e2; color:#b91c1c; font-size:10px; font-weight:900; padding:2px 7px; border-radius:6px;">SUSPENDIDO</span>'
        btn_est = "Suspender" if activo else "Activar"
        filas_html += f"""
        <div style="display:flex; justify-content:space-between; align-items:center; padding:12px; border-bottom:1px solid #f1f5f9; gap:8px;">
            <div style="min-width:0;">
                <div style="font-size:13.5px; font-weight:800; color:#0f172a;">{s['nombre']} {badge}</div>
                <div style="font-size:11px; color:#64748b; margin-top:2px;">Usuario: <b>{s['usuario']}</b> • Rol: <b>{s['rol']}</b></div>
            </div>
            <div style="display:flex; gap:6px; flex-shrink:0;">
                <form action="/subusuarios/estado/{s['id']}" method="POST" style="margin:0;">
                    <button type="submit" style="background:#e2e8f0; color:#334155; border:none; border-radius:7px; padding:6px 9px; font-size:11px; font-weight:800; cursor:pointer;">{btn_est}</button>
                </form>
                <form action="/subusuarios/eliminar/{s['id']}" method="POST" style="margin:0;">
                    <button type="submit" style="background:#fee2e2; color:#b91c1c; border:1px solid #fecaca; border-radius:7px; padding:6px 8px; font-size:11px; font-weight:800; cursor:pointer;">✕</button>
                </form>
            </div>
        </div>"""

    if not filas_html:
        filas_html = '<div style="padding:22px; text-align:center; color:#94a3b8; font-size:12px; font-weight:600;">Aún no has creado secretarias ni supervisores.</div>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AVANTA MASTER • Equipo y Sub-usuarios</title>
    <style>
        * {{ box-sizing:border-box; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; padding:0; }}
        body {{ background:#f1f5f9; color:#0f172a; padding:14px 14px 40px 14px; }}
        .wrap {{ max-width:580px; margin:0 auto; }}
        .top {{ background:linear-gradient(135deg,#0b1f44,#0f2b5c,#b45309); color:#fff; border-radius:18px; padding:16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; }}
        .card {{ background:#fff; border-radius:16px; border:1px solid #e2e8f0; padding:15px; margin-bottom:12px; box-shadow:0 2px 8px rgba(15,23,42,0.04); }}
        .lbl {{ font-size:10.5px; font-weight:800; color:#64748b; text-transform:uppercase; letter-spacing:0.4px; display:block; margin-bottom:4px; }}
        input, select {{ width:100%; padding:10px 12px; border:1.5px solid #cbd5e1; border-radius:10px; font-size:13.5px; font-weight:700; color:#0f172a; margin-bottom:10px; background:#fff; }}
        @media (min-width: 960px) {{ body {{ padding: 24px 36px 50px 36px; }} .wrap {{ max-width: 1320px; }} }}
    </style>
</head>
<body>
<div class="wrap">
    <div class="top">
        <div>
            <div style="font-size:16px; font-weight:900;">Equipo y Sub-usuarios</div>
            <div style="font-size:11px; color:#fde68a; margin-top:2px;">Accesos para secretarias y supervisores sin clave de dueño</div>
        </div>
        <a href="/rutas" style="background:rgba(255,255,255,0.18); color:#fff; text-decoration:none; padding:8px 12px; border-radius:10px; font-size:12px; font-weight:800;">← Rutas</a>
    </div>

    {aviso}

    <div class="card">
        <div style="font-size:13.5px; font-weight:900; color:#0f2b5c; margin-bottom:10px;">Crear Nuevo Acceso</div>
        <form action="/subusuarios/crear" method="POST">
            <label class="lbl">Nombre Completo</label>
            <input type="text" name="nombre" required placeholder="Ej. María Gómez">
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
                <div>
                    <label class="lbl">Usuario de Ingreso</label>
                    <input type="text" name="usuario" required placeholder="Ej. secretaria1">
                </div>
                <div>
                    <label class="lbl">Contraseña</label>
                    <input type="text" name="clave" required placeholder="Mínimo 4 caracteres">
                </div>
            </div>
            <label class="lbl">Rol Asignado</label>
            <select name="rol">
                <option value="Secretaria">Secretaria / Digitadora</option>
                <option value="Supervisor">Supervisor de Rutas</option>
            </select>
            <button type="submit" style="width:100%; padding:12px; background:#0f2b5c; color:#fff; border:none; border-radius:11px; font-weight:800; font-size:13.5px; cursor:pointer;">Crear Usuario</button>
        </form>
    </div>

    <div class="card" style="padding:0; overflow:hidden;">
        <div style="padding:12px 14px; font-size:12px; font-weight:900; color:#0f2b5c; background:#f8fafc; border-bottom:1px solid #e2e8f0; text-transform:uppercase;">
            Personal Registrado ({len(lista)})
        </div>
        {filas_html}
    </div>
</div>
</body>
</html>"""


@app.route("/subusuarios/crear", methods=["POST"])
@solo_dueno_required
def crear_subusuario():
    emp_id = int(session.get("empresa_id") or 1)
    nombre = str(request.form.get("nombre") or "").strip()
    usuario = str(request.form.get("usuario") or "").strip()
    clave = str(request.form.get("clave") or "").strip()
    rol = str(request.form.get("rol") or "Secretaria").strip()

    if len(clave) < 4:
        return redirect("/subusuarios?err=clave")
    if nombre and usuario:
        conn = get_db()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1 FROM empresas WHERE LOWER(usuario_dueno) = LOWER(%s) LIMIT 1", (usuario,))
                existe_emp = cursor.fetchone()
                cursor.execute("SELECT 1 FROM subusuarios WHERE LOWER(usuario) = LOWER(%s) LIMIT 1", (usuario,))
                existe_sub = cursor.fetchone()
                if existe_emp or existe_sub:
                    return redirect("/subusuarios?err=duplicado")
                f_hoy = ahora_local().strftime("%Y-%m-%d %H:%M")
                cursor.execute("""
                    INSERT INTO subusuarios (empresa_id, nombre, usuario, clave, rol, estado, fecha_creacion)
                    VALUES (%s, %s, %s, %s, %s, 'Activa', %s)
                """, (emp_id, nombre, usuario, generate_password_hash(clave), rol, f_hoy))
            conn.commit()
            return redirect("/subusuarios?ok=creado")
        except Exception as e:
            print(f"Error al crear subusuario: {e}")
            conn.rollback()
    return redirect("/subusuarios")


@app.route("/subusuarios/estado/<int:sub_id>", methods=["POST"])
@solo_dueno_required
def toggle_estado_subusuario(sub_id):
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE subusuarios
                SET estado = CASE WHEN estado = 'Activa' THEN 'Suspendida' ELSE 'Activa' END
                WHERE id = %s AND empresa_id = %s
            """, (sub_id, emp_id))
        conn.commit()
    except Exception as e:
        print(f"Error al cambiar estado subusuario: {e}")
        conn.rollback()
    return redirect("/subusuarios")


@app.route("/subusuarios/eliminar/<int:sub_id>", methods=["POST"])
@solo_dueno_required
def eliminar_subusuario(sub_id):
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM subusuarios WHERE id = %s AND empresa_id = %s", (sub_id, emp_id))
        conn.commit()
    except Exception as e:
        print(f"Error al eliminar subusuario: {e}")
        conn.rollback()
    return redirect("/subusuarios")

@app.route("/api/anular_pago/<int:pago_id>", methods=["POST"])
@solo_dueno_required
def api_anular_pago(pago_id):
    emp_id = int(session.get("empresa_id") or 1)
    conn = get_db()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT p.id, p.cliente_id, p.valor_pagado, c.nombre, c.ruta_id
                FROM pagos p
                JOIN clientes c ON p.cliente_id = c.id
                WHERE p.id = %s AND COALESCE(c.empresa_id, 1) = %s
            """, (pago_id, emp_id))
            row = cursor.fetchone()
            if not row:
                return jsonify({"status": "error", "message": "Pago no encontrado."}), 404
            d = dict(row)
            monto_p = Decimal(str(d.get("valor_pagado") or "0"))
            cid = int(d["cliente_id"])
            rid = int(d["ruta_id"])
            nom_cli = str(d.get("nombre") or "")

            cursor.execute("""
                UPDATE pagos
                SET pagado = 0, valor_pagado = 0, fecha_pago_real = NULL
                WHERE id = %s
            """, (pago_id,))

            if monto_p > 0 and nom_cli:
                cursor.execute("""
                    DELETE FROM balance_movimientos
                    WHERE id IN (
                        SELECT id FROM balance_movimientos
                        WHERE ruta_id = %s
                          AND tipo = 'Entrada'
                          AND categoria = 'Cobranza'
                          AND concepto LIKE %s
                          AND monto = %s
                        ORDER BY id DESC LIMIT 1
                    )
                """, (rid, f"%{nom_cli}%", monto_p))

            cursor.execute("UPDATE clientes SET estado = 'Activo' WHERE id = %s AND estado = 'Inactivo'", (cid,))
        conn.commit()
        return jsonify({"status": "ok"})
    except Exception as e:
        print(f"Error en api_anular_pago: {e}")
        conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

def _calcular_distancia_metros(lat1, lon1, lat2, lon2):
    try:
        la1, lo1 = float(str(lat1).strip()), float(str(lon1).strip())
        la2, lo2 = float(str(lat2).strip()), float(str(lon2).strip())
        if la1 == 0 or lo1 == 0 or la2 == 0 or lo2 == 0:
            return None
        import math
        r = 6371000.0
        phi1, phi2 = math.radians(la1), math.radians(la2)
        dphi = math.radians(la2 - la1)
        dlambda = math.radians(lo2 - lo1)
        a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
        return round(2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a)))
    except Exception:
        return None

@app.route("/api/auditoria-gps")
def api_auditoria_gps():
    if not session.get("dueno_autenticado") and not session.get("autenticado"):
        return jsonify({"status": "error", "message": "No autorizado"}), 401

    emp_id = int(session.get("empresa_id") or session.get("dueno_empresa_id") or 1)
    rid_param = request.args.get("ruta_id", type=int) or request.args.get("ruta", type=int)
    rid = rid_param or int(session.get("ruta_id") or 0)
    fecha_filtro = str(request.args.get("fecha") or "").strip()[:10]
    cliente_id = request.args.get("cliente_id", type=int)

    conn = get_db()
    visitas = []
    try:
        with conn.cursor() as cursor:
            # Valida que la ruta pertenezca a la empresa; si no, toma la primera ruta activa de esa empresa
            cursor.execute("SELECT id FROM rutas WHERE id = %s AND empresa_id = %s", (rid, emp_id))
            if not cursor.fetchone():
                cursor.execute("SELECT id FROM rutas WHERE empresa_id = %s ORDER BY id ASC LIMIT 1", (emp_id,))
                row_r = cursor.fetchone()
                if row_r:
                    rid = int(dict(row_r)["id"] if isinstance(row_r, dict) else row_r[0])

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS visitas_gps (
                    id SERIAL PRIMARY KEY,
                    empresa_id INTEGER NOT NULL DEFAULT 1,
                    ruta_id INTEGER NOT NULL DEFAULT 1,
                    cliente_id INTEGER NOT NULL,
                    tipo_gestion TEXT NOT NULL,
                    detalle TEXT DEFAULT '',
                    monto NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                    latitud TEXT DEFAULT '',
                    longitud TEXT DEFAULT '',
                    fecha_hora TEXT NOT NULL
                )
            """)
            if cliente_id:
                cursor.execute("""
                    SELECT v.id, v.cliente_id, COALESCE(c.nombre, 'Cliente') AS cliente_nombre,
                           v.tipo_gestion, v.detalle, v.monto,
                           v.latitud, v.longitud, v.fecha_hora,
                           COALESCE(c.latitud, '') AS local_lat,
                           COALESCE(c.longitud, '') AS local_lon
                    FROM visitas_gps v
                    LEFT JOIN clientes c ON c.id = v.cliente_id
                    WHERE COALESCE(v.empresa_id, 1) = %s
                      AND v.ruta_id = %s
                      AND v.cliente_id = %s
                    ORDER BY v.id DESC
                    LIMIT 30
                """, (emp_id, rid, cliente_id))
            else:
                if not fecha_filtro:
                    cursor.execute("SELECT TO_CHAR(NOW() AT TIME ZONE 'America/Guayaquil', 'YYYY-MM-DD') AS hoy")
                    row_hoy = cursor.fetchone()
                    fecha_filtro = (dict(row_hoy).get("hoy") if isinstance(row_hoy, dict) else row_hoy[0]) or ""
                cursor.execute("""
                    SELECT v.id, v.cliente_id, COALESCE(c.nombre, 'Cliente') AS cliente_nombre,
                           v.tipo_gestion, v.detalle, v.monto,
                           v.latitud, v.longitud, v.fecha_hora,
                           COALESCE(c.latitud, '') AS local_lat,
                           COALESCE(c.longitud, '') AS local_lon
                    FROM visitas_gps v
                    LEFT JOIN clientes c ON c.id = v.cliente_id
                    WHERE COALESCE(v.empresa_id, 1) = %s
                      AND v.ruta_id = %s
                      AND LEFT(COALESCE(v.fecha_hora, ''), 10) = %s
                    ORDER BY v.id DESC
                    LIMIT 100
                """, (emp_id, rid, fecha_filtro))

            for row in cursor.fetchall():
                d = dict(row) if isinstance(row, dict) else {
                    "id": row[0], "cliente_id": row[1], "cliente_nombre": row[2],
                    "tipo_gestion": row[3], "detalle": row[4], "monto": row[5],
                    "latitud": row[6], "longitud": row[7], "fecha_hora": row[8],
                    "local_lat": row[9], "local_lon": row[10]
                }
                dist_m = _calcular_distancia_metros(
                    d.get("latitud"), d.get("longitud"),
                    d.get("local_lat"), d.get("local_lon")
                )
                visitas.append({
                    "id": d.get("id"),
                    "cliente_id": d.get("cliente_id"),
                    "cliente": d.get("cliente_nombre") or "Cliente",
                    "tipo": d.get("tipo_gestion") or "VISITA",
                    "detalle": d.get("detalle") or "",
                    "monto": float(d.get("monto") or 0),
                    "lat": str(d.get("latitud") or "").strip(),
                    "lon": str(d.get("longitud") or "").strip(),
                    "fecha_hora": str(d.get("fecha_hora") or ""),
                    "distancia_m": dist_m
                })
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"Error en api_auditoria_gps: {e}")
        return jsonify({"status": "error", "visitas": []}), 500

    return jsonify({"status": "ok", "visitas": visitas})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False)

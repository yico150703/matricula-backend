"""Funciones y triggers de la base de datos (PostgreSQL).

Las reglas más importantes del proceso de horarios no dependen solo de la API: la propia base las hace
cumplir, aunque alguien modifique los datos directamente (pgAdmin, psql u otro sistema).

Funciones
  fn_docente_habilitado(docente, fac, esc, plan, curso)  -> boolean
      ¿El docente está habilitado para dictar ese curso? (tabla docente_curso)
  fn_carga_horaria_docente(docente, periodo)              -> numeric
      Horas semanales que el docente ya tiene asignadas en un período (suma de sus sesiones).

Triggers
  trg_validar_docente_seccion   BEFORE INSERT/UPDATE OF id_docente ON horario_d_c_seccion
      Impide asignar a una sección un docente que no está habilitado para ese curso.
  trg_proteger_habilitacion     BEFORE DELETE ON docente_curso
      Impide quitar una habilitación mientras el docente dicta ese curso en un período abierto.
  trg_auditar_docente_seccion   AFTER INSERT/UPDATE OF id_docente/DELETE ON horario_d_c_seccion
      Registra en auditoria_docente cada cambio de docente (quién lo tenía, quién lo tiene, cuándo).

Todo se instala de forma idempotente (CREATE OR REPLACE / DROP TRIGGER IF EXISTS) en cada arranque,
desde scripts/seed_database_completa.py. En SQLite (desarrollo sin PostgreSQL) no se instala nada:
la API valida las mismas reglas por su cuenta.

El mismo SQL está en docs/triggers_funciones.sql para revisarlo o ejecutarlo a mano.
"""
from .extensions import db

# Código de error propio de los triggers: la API lo traduce a un mensaje para el usuario (errors.py)
SQLSTATE_REGLA = "P0001"

FUNCIONES = [
    # ------------------------------------------------------------------ funciones
    """
CREATE OR REPLACE FUNCTION fn_docente_habilitado(
    p_docente INTEGER, p_fac SMALLINT, p_esc SMALLINT, p_plan SMALLINT, p_curso INTEGER
) RETURNS BOOLEAN
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1
          FROM docente_curso dc
         WHERE dc.id_docente = p_docente
           AND dc.cod_fac = p_fac AND dc.cod_esc = p_esc AND dc.corr_pe = p_plan
           AND dc.cod_curso = p_curso
    );
$$;
""",
    """
CREATE OR REPLACE FUNCTION fn_carga_horaria_docente(p_docente INTEGER, p_periodo VARCHAR)
RETURNS NUMERIC
LANGUAGE sql STABLE AS $$
    SELECT COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (b.hora_fin - b.hora_inicio)) / 3600.0)::numeric, 2), 0)
      FROM horario_d_c_seccion s
      JOIN horario_cab c ON c.id_horario = s.id_horario
      -- Cada bloque semanal de la sección; si no tiene detalle se usa su horario principal
      CROSS JOIN LATERAL (
            SELECT ss.hora_inicio, ss.hora_fin FROM seccion_sesion ss WHERE ss.id_seccion = s.id_seccion
            UNION ALL
            SELECT s.hora_inicio, s.hora_fin
             WHERE NOT EXISTS (SELECT 1 FROM seccion_sesion x WHERE x.id_seccion = s.id_seccion)
      ) b
     WHERE s.id_docente = p_docente
       AND c.cod_per_acad = p_periodo;
$$;
""",
    # ------------------------------------------------------------------ trigger 1: validar habilitación
    """
CREATE OR REPLACE FUNCTION fn_trg_validar_docente_seccion() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_fac   SMALLINT;
    v_esc   SMALLINT;
    v_plan  SMALLINT;
    v_curso VARCHAR;
    v_doc   VARCHAR;
BEGIN
    IF NEW.id_docente IS NULL THEN
        RETURN NEW;  -- «Docente por asignar» siempre se permite
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.id_docente IS NOT DISTINCT FROM OLD.id_docente THEN
        RETURN NEW;  -- no cambió el docente
    END IF;

    SELECT c.cod_fac, c.cod_esc, c.corr_pe INTO v_fac, v_esc, v_plan
      FROM horario_cab c
     WHERE c.id_horario = NEW.id_horario;

    IF NOT fn_docente_habilitado(NEW.id_docente, v_fac, v_esc, v_plan, NEW.cod_curso) THEN
        SELECT cu.den_curso INTO v_curso
          FROM curso cu
         WHERE cu.cod_fac = v_fac AND cu.cod_esc = v_esc AND cu.corr_pe = v_plan AND cu.cod_curso = NEW.cod_curso;
        SELECT TRIM(COALESCE(a.apellidos, '') || ' ' || a.nombres) INTO v_doc
          FROM administrador a
         WHERE a.id_admin = NEW.id_docente;
        RAISE EXCEPTION 'El docente % no está habilitado para dictar %. Habilítalo primero en «Docentes habilitados».',
                        COALESCE(v_doc, NEW.id_docente::text), COALESCE(v_curso, NEW.cod_curso::text)
              USING ERRCODE = 'P0001', HINT = 'docente_no_habilitado';
    END IF;
    RETURN NEW;
END;
$$;
""",
    "DROP TRIGGER IF EXISTS trg_validar_docente_seccion ON horario_d_c_seccion;",
    """
CREATE TRIGGER trg_validar_docente_seccion
    BEFORE INSERT OR UPDATE OF id_docente ON horario_d_c_seccion
    FOR EACH ROW EXECUTE FUNCTION fn_trg_validar_docente_seccion();
""",
    # ------------------------------------------------------------------ trigger 2: proteger habilitaciones en uso
    """
CREATE OR REPLACE FUNCTION fn_trg_proteger_habilitacion() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_total    INTEGER;
    v_periodos VARCHAR;
    v_curso    VARCHAR;
BEGIN
    -- Si la fila se borra en cascada (se eliminó el curso o el docente) no se bloquea
    IF pg_trigger_depth() > 1 THEN
        RETURN OLD;
    END IF;

    SELECT COUNT(*), STRING_AGG(DISTINCT c.cod_per_acad, ', ')
      INTO v_total, v_periodos
      FROM horario_d_c_seccion s
      JOIN horario_cab c        ON c.id_horario = s.id_horario
      JOIN periodo_academico p  ON p.cod_per_acad = c.cod_per_acad
      LEFT JOIN proceso_horario ph ON ph.id_periodo = p.unique_id
     WHERE s.id_docente = OLD.id_docente
       AND s.cod_curso = OLD.cod_curso
       AND c.cod_fac = OLD.cod_fac AND c.cod_esc = OLD.cod_esc AND c.corr_pe = OLD.corr_pe
       AND p.estado NOT IN ('cerrado', 'historico')
       AND COALESCE(ph.fase, 1) < 7;

    IF v_total > 0 THEN
        SELECT cu.den_curso INTO v_curso
          FROM curso cu
         WHERE cu.cod_fac = OLD.cod_fac AND cu.cod_esc = OLD.cod_esc AND cu.corr_pe = OLD.corr_pe AND cu.cod_curso = OLD.cod_curso;
        RAISE EXCEPTION 'No se puede quitar %: el docente lo dicta en % sección(es) del período %. Reasigna esas secciones primero.',
                        COALESCE(v_curso, OLD.cod_curso::text), v_total, v_periodos
              USING ERRCODE = 'P0001', HINT = 'habilitacion_en_uso';
    END IF;
    RETURN OLD;
END;
$$;
""",
    "DROP TRIGGER IF EXISTS trg_proteger_habilitacion ON docente_curso;",
    """
CREATE TRIGGER trg_proteger_habilitacion
    BEFORE DELETE ON docente_curso
    FOR EACH ROW EXECUTE FUNCTION fn_trg_proteger_habilitacion();
""",
    # ------------------------------------------------------------------ trigger 3: auditoría
    """
CREATE OR REPLACE FUNCTION fn_trg_auditar_docente_seccion() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_fila    horario_d_c_seccion%ROWTYPE;
    v_periodo VARCHAR;
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- Las eliminaciones en cascada (reinicio del catálogo) y las secciones sin docente no se auditan
        IF OLD.id_docente IS NULL OR pg_trigger_depth() > 1 THEN
            RETURN OLD;
        END IF;
        v_fila := OLD;
    ELSE
        IF TG_OP = 'INSERT' AND NEW.id_docente IS NULL THEN
            RETURN NEW;
        END IF;
        IF TG_OP = 'UPDATE' AND NEW.id_docente IS NOT DISTINCT FROM OLD.id_docente THEN
            RETURN NEW;
        END IF;
        v_fila := NEW;
    END IF;

    SELECT c.cod_per_acad INTO v_periodo FROM horario_cab c WHERE c.id_horario = v_fila.id_horario;

    INSERT INTO auditoria_docente (operacion, id_seccion, cod_per_acad, cod_curso, cod_seccion,
                                   id_docente_anterior, id_docente_nuevo, usuario_bd, fecha)
    VALUES (TG_OP, v_fila.id_seccion, v_periodo, v_fila.cod_curso, v_fila.cod_seccion,
            CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE OLD.id_docente END,
            CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE NEW.id_docente END,
            current_user, (now() AT TIME ZONE 'utc'));

    RETURN COALESCE(NEW, OLD);
END;
$$;
""",
    "DROP TRIGGER IF EXISTS trg_auditar_docente_seccion ON horario_d_c_seccion;",
    """
CREATE TRIGGER trg_auditar_docente_seccion
    AFTER INSERT OR UPDATE OF id_docente OR DELETE ON horario_d_c_seccion
    FOR EACH ROW EXECUTE FUNCTION fn_trg_auditar_docente_seccion();
""",
]


def es_postgres():
    return db.engine.dialect.name == "postgresql"


def instalar_logica_bd():
    """Crea o actualiza las funciones y triggers. Devuelve False si la base no es PostgreSQL."""
    if not es_postgres():
        return False
    for sentencia in FUNCIONES:
        db.session.execute(db.text(sentencia))
    db.session.commit()
    return True


def sql_completo():
    """Texto de todo el SQL (para docs/triggers_funciones.sql)."""
    return "\n".join(s.strip() + "\n" for s in FUNCIONES)

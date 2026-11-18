"""Plantillas de horario y habilitaciones docente-curso (lógica compartida por la API y el script de arranque)."""
from sqlalchemy.orm import selectinload

from .errors import ApiError
from .extensions import db
from .models import (
    DocenteCurso,
    HorarioCab,
    HorarioDCSeccion,
    PlantillaHorario,
    PlantillaSeccion,
    PlantillaSesion,
)

SIN_ASIGNAR = "POR ASIGNAR"
PLAN_SISTEMAS = (1, 1, 1)  # FIIS · Ing. de Sistemas · Plan 2019 (el sistema hoy programa solo este plan)


def tipo_semestre(periodo):
    """'1' para los períodos -1 (ciclos impares) y '2' para los -2 (ciclos pares)."""
    return "1" if periodo.cod_per_acad.endswith("-1") else "2"


def nombre_valido(nombre):
    nombre = " ".join(str(nombre or "").split())
    if len(nombre) < 3:
        raise ApiError("datos_invalidos", "Ponle a la plantilla un nombre de al menos 3 caracteres.", 400)
    if len(nombre) > 120:
        raise ApiError("datos_invalidos", "El nombre de la plantilla admite hasta 120 caracteres.", 400)
    return nombre


def secciones_de(periodo):
    cab = HorarioCab.query.filter_by(cod_per_acad=periodo.cod_per_acad, cod_fac=1, cod_esc=1, corr_pe=1).first()
    if not cab:
        return []
    return (
        HorarioDCSeccion.query.filter_by(id_horario=cab.id_horario)
        .options(selectinload(HorarioDCSeccion.sesiones))
        .order_by(HorarioDCSeccion.semestre_corr, HorarioDCSeccion.cod_curso, HorarioDCSeccion.cod_seccion)
        .all()
    )


def guardar_desde_periodo(periodo, nombre, descripcion=None, id_autor=None):
    """Guarda toda la programación del período (horarios, aulas y docentes) como una plantilla nueva."""
    nombre = nombre_valido(nombre)
    if PlantillaHorario.query.filter(db.func.lower(PlantillaHorario.nombre) == nombre.lower()).first():
        raise ApiError("plantilla_duplicada", f"Ya existe una plantilla llamada «{nombre}». Usa otro nombre.", 409)
    secciones = secciones_de(periodo)
    if not secciones:
        raise ApiError("sin_secciones", f"{periodo.cod_per_acad} aún no tiene secciones para guardar como plantilla.", 409)
    fac, esc, plan = PLAN_SISTEMAS
    plantilla = PlantillaHorario(
        nombre=nombre, descripcion=(str(descripcion or "").strip()[:300] or None), tipo_semestre=tipo_semestre(periodo),
        cod_fac=fac, cod_esc=esc, corr_pe=plan, origen=periodo.cod_per_acad, id_autor=id_autor,
    )
    db.session.add(plantilla)
    db.session.flush()
    for s in secciones:
        ps = PlantillaSeccion(
            id_plantilla=plantilla.id, cod_fac=fac, cod_esc=esc, corr_pe=plan, cod_curso=s.cod_curso,
            semestre_corr=s.semestre_corr, cod_seccion=s.cod_seccion, turno=s.turno or "M", cupo=s.cupo_maximo,
            id_docente=s.id_docente,
        )
        db.session.add(ps)
        db.session.flush()
        for b in s.bloques():
            aula = b.aula or s.aula
            db.session.add(PlantillaSesion(
                id_plantilla_seccion=ps.id, dia=b.dia, hora_inicio=b.hora_inicio, hora_fin=b.hora_fin,
                aula=None if not aula or aula == SIN_ASIGNAR else aula,
            ))
    db.session.flush()
    return plantilla


def plantilla_dict(p, periodo=None):
    secs = p.secciones
    data = {
        "id": p.id,
        "nombre": p.nombre,
        "descripcion": p.descripcion,
        "tipo_semestre": p.tipo_semestre,
        "origen": p.origen,
        "autor": p.autor.to_dict()["nombre_completo"] if p.autor else None,
        "id_autor": p.id_autor,
        "creado_en": p.creado_en.isoformat() + "Z",
        "secciones": len(secs),
        "cursos": len({s.cod_curso for s in secs}),
        "con_docente": sum(1 for s in secs if s.id_docente),
        "con_aula": sum(1 for s in secs if s.sesiones and all(x.aula for x in s.sesiones)),
    }
    if periodo is not None:
        data["compatible"] = p.tipo_semestre == tipo_semestre(periodo)
    return data


# ---------------------------------------------------------------------------
# Habilitaciones docente-curso
# ---------------------------------------------------------------------------
def esta_habilitado(id_docente, cod_curso, plan=PLAN_SISTEMAS):
    fac, esc, pe = plan
    return db.session.get(DocenteCurso, (id_docente, fac, esc, pe, cod_curso)) is not None


def habilitar(id_docente, cod_curso, id_otorgado_por=None, plan=PLAN_SISTEMAS):
    """Crea la habilitación si no existe. Devuelve True si la creó."""
    if esta_habilitado(id_docente, cod_curso, plan):
        return False
    fac, esc, pe = plan
    db.session.add(DocenteCurso(id_docente=id_docente, cod_fac=fac, cod_esc=esc, corr_pe=pe, cod_curso=cod_curso, id_otorgado_por=id_otorgado_por))
    db.session.flush()
    return True


def cursos_habilitados(plan=PLAN_SISTEMAS):
    """{id_docente: {cod_curso, ...}} de todo el plan."""
    fac, esc, pe = plan
    mapa = {}
    for id_docente, cod_curso in db.session.query(DocenteCurso.id_docente, DocenteCurso.cod_curso).filter_by(cod_fac=fac, cod_esc=esc, corr_pe=pe):
        mapa.setdefault(id_docente, set()).add(cod_curso)
    return mapa


def exigir_habilitado(docente, curso):
    """Regla de la API (en PostgreSQL la repite el trigger trg_validar_docente_seccion)."""
    if docente and curso and not esta_habilitado(docente.id_admin, curso.cod_curso, (curso.cod_fac, curso.cod_esc, curso.corr_pe)):
        raise ApiError(
            "docente_no_habilitado",
            f"{docente.nombre_docente} no está habilitado para dictar {curso.den_curso}. "
            "El Jefe de Departamento o el Director deben habilitarlo en «Docentes habilitados».",
            409,
        )

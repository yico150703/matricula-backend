"""Plantillas de horario y docentes habilitados por curso.

Plantillas: una programación completa (secciones, turnos, días/horas, aulas y docentes) guardada para
reutilizarla. Cada rol aplica la parte que le corresponde en su fase:
  Jefe de Departamento (fase 1)  crea las secciones con sus horarios.
  Director de Escuela  (fase 2)  asigna los docentes (solo si están habilitados y sin cruces).
  Asistente de Escuela (fase 3)  asigna las aulas (solo si están libres a esa hora).
Lo que no se puede aplicar se informa con su motivo; nunca se deja la programación a medias por un error.

Habilitaciones: qué cursos puede dictar cada docente (tabla docente_curso). Las administran el Jefe de
Departamento, el Director y el administrador; el selector de docentes solo ofrece a los habilitados.
"""
from datetime import datetime

from flask import Blueprint, jsonify, request
from sqlalchemy.orm import selectinload

from ..errors import ApiError, entero
from ..extensions import db
from ..models import (
    DIAS,
    Administrador,
    Curso,
    DocenteCurso,
    HorarioCab,
    HorarioDCSeccion,
    HorarioDCurso,
    PeriodoAcademico,
    PlantillaHorario,
    PlantillaSeccion,
    ProcesoHorario,
    SeccionSesion,
    TIPOS_SEMESTRE,
)
from ..plantillas import PLAN_SISTEMAS, cursos_habilitados, esta_habilitado, guardar_desde_periodo, plantilla_dict, tipo_semestre
from ..security import roles_required
from .proceso import (
    GESTORES,
    NOMBRE_TURNO,
    SECCION_ELECTIVO,
    SECCIONES,
    SIN_ASIGNAR,
    aplicar_aula,
    aplicar_docente,
    aplicar_sesiones,
    cabecera,
    ciclos_del_periodo,
    obtener_proceso,
    periodo_o_404,
    registrar,
    secciones_periodo,
    validar_sesiones,
    verificar_aula,
    verificar_docente,
    verificar_horas_plan,
    verificar_turno,
    yo,
    _hora,
)

bp = Blueprint("plantillas", __name__)

EDITAN_HABILITACIONES = ("jefe", "director", "admin")


def plantilla_o_404(id_plantilla):
    p = (
        PlantillaHorario.query.options(selectinload(PlantillaHorario.secciones).selectinload(PlantillaSeccion.sesiones))
        .filter_by(id=id_plantilla)
        .first()
    )
    if not p:
        raise ApiError("plantilla_no_encontrada", "La plantilla no existe.", 404)
    return p


def cursos_del_plan():
    fac, esc, pe = PLAN_SISTEMAS
    return {c.cod_curso: c for c in Curso.query.filter_by(cod_fac=fac, cod_esc=esc, corr_pe=pe).all()}


def hhmm(t):
    return t.strftime("%H:%M")


# ---------------------------------------------------------------------------
# Consulta, creación y eliminación de plantillas
# ---------------------------------------------------------------------------
@bp.get("/proceso/plantillas")
@roles_required(*GESTORES, "admin")
def listar():
    yo()
    periodo = periodo_o_404(request.args.get("periodo", type=int)) if request.args.get("periodo") else None
    lista = (
        PlantillaHorario.query.options(selectinload(PlantillaHorario.secciones).selectinload(PlantillaSeccion.sesiones))
        .order_by(PlantillaHorario.creado_en.desc())
        .all()
    )
    data = [plantilla_dict(p, periodo) for p in lista]
    if periodo is not None:
        data.sort(key=lambda x: not x["compatible"])  # primero las del mismo tipo de semestre
    return jsonify(plantillas=data, tipos=TIPOS_SEMESTRE)


@bp.get("/proceso/plantillas/<int:id_plantilla>")
@roles_required(*GESTORES, "admin")
def ver(id_plantilla):
    yo()
    p = plantilla_o_404(id_plantilla)
    cursos = cursos_del_plan()
    habilitados = cursos_habilitados()
    secciones = []
    for s in p.secciones:
        c = cursos.get(s.cod_curso)
        secciones.append({
            "cod_curso": s.cod_curso,
            "curso": c.den_curso if c else str(s.cod_curso),
            "codigo_curso": c.codigo_asignatura if c else "",
            "ciclo": s.semestre_corr,
            "cod_seccion": s.cod_seccion,
            "turno": s.turno,
            "cupo": s.cupo,
            "sesiones": [{"dia": x.dia, "hora_inicio": hhmm(x.hora_inicio), "hora_fin": hhmm(x.hora_fin), "aula": x.aula} for x in s.sesiones],
            "docente": s.docente.nombre_docente if s.docente else None,
            "docente_habilitado": bool(s.id_docente and s.cod_curso in habilitados.get(s.id_docente, ())),
        })
    return jsonify(plantilla={**plantilla_dict(p), "detalle": secciones})


@bp.post("/proceso/<int:id_periodo>/plantillas")
@roles_required(*GESTORES, "admin")
def guardar(id_periodo):
    user = yo()
    periodo = periodo_o_404(id_periodo)
    data = request.get_json(silent=True) or {}
    plantilla = guardar_desde_periodo(periodo, data.get("nombre"), data.get("descripcion"), user.id_admin)
    registrar(obtener_proceso(periodo), user, f"Guardó la programación como plantilla «{plantilla.nombre}»")
    db.session.commit()
    return jsonify(plantilla=plantilla_dict(plantilla, periodo), message=f"Plantilla «{plantilla.nombre}» guardada con {len(plantilla.secciones)} secciones."), 201


@bp.delete("/proceso/plantillas/<int:id_plantilla>")
@roles_required(*GESTORES, "admin")
def eliminar(id_plantilla):
    user = yo()
    p = plantilla_o_404(id_plantilla)
    if user.rol not in ("jefe", "admin") and p.id_autor != user.id_admin:
        raise ApiError("acceso_denegado", "Solo quien creó la plantilla, el Jefe de Departamento o el administrador pueden eliminarla.", 403)
    nombre = p.nombre
    ProcesoHorario.query.filter_by(id_plantilla=p.id).update({ProcesoHorario.id_plantilla: None, ProcesoHorario.plantilla_pasos: ""}, synchronize_session=False)
    db.session.delete(p)
    db.session.commit()
    return jsonify(message=f"Plantilla «{nombre}» eliminada.")


# ---------------------------------------------------------------------------
# Aplicar una plantilla (cada rol su parte)
# ---------------------------------------------------------------------------
def nombre_curso(cursos, cod):
    c = cursos.get(cod)
    return c.den_curso if c else str(cod)


def aplicar_horarios(periodo, proceso, plantilla, reemplazar, user):
    """Jefe · fase 1: crea las secciones de la plantilla (sin docentes ni aulas)."""
    cursos = cursos_del_plan()
    cab = cabecera(periodo)
    existentes = secciones_periodo(periodo)
    if reemplazar and existentes:
        for s in existentes:
            db.session.delete(s)
        HorarioDCurso.query.filter_by(id_horario=cab.id_horario).delete(synchronize_session=False)
        db.session.flush()
        existentes = []
    ocupadas = {(s.cod_curso, s.cod_seccion) for s in existentes}
    ciclos = set(ciclos_del_periodo(periodo))
    nuevo = (db.session.query(db.func.max(HorarioDCSeccion.id_seccion)).scalar() or 0) + 1
    creadas, omitidas, ajustadas = 0, [], []

    for ps in plantilla.secciones:
        curso = cursos.get(ps.cod_curso)
        etiqueta = f"{nombre_curso(cursos, ps.cod_curso)} ({ps.cod_seccion})"
        if not curso:
            omitidas.append({"seccion": etiqueta, "motivo": "El curso ya no está en el plan de estudios."})
            continue
        if curso.semestre not in ciclos:
            omitidas.append({"seccion": etiqueta, "motivo": f"El ciclo {curso.semestre} no se dicta en {periodo.cod_per_acad}."})
            continue
        letras_validas = (SECCION_ELECTIVO,) if curso.mencion_electiva else SECCIONES
        if ps.cod_seccion not in letras_validas:
            omitidas.append({"seccion": etiqueta, "motivo": f"Sección no válida para este curso (usa {', '.join(letras_validas)})."})
            continue
        if (ps.cod_curso, ps.cod_seccion) in ocupadas:
            omitidas.append({"seccion": etiqueta, "motivo": "Ya existe en el período (se conservó la actual)."})
            continue
        try:
            limpias = validar_sesiones([{"dia": x.dia, "hora_inicio": hhmm(x.hora_inicio), "hora_fin": hhmm(x.hora_fin)} for x in ps.sesiones])
            verificar_horas_plan(curso, limpias)
            turno = turno_que_encaja(ps.turno, limpias)
        except ApiError as err:
            omitidas.append({"seccion": etiqueta, "motivo": err.detail})
            continue
        if turno != ps.turno:
            ajustadas.append({"seccion": etiqueta, "ajustada": True, "motivo": f"Creada con el turno corregido: la plantilla decía {NOMBRE_TURNO[ps.turno]}, pero sus horas son del turno {NOMBRE_TURNO[turno]}."})

        hc = db.session.get(HorarioDCurso, (cab.id_horario, curso.semestre, curso.cod_curso))
        if not hc:
            hc = HorarioDCurso(id_horario=cab.id_horario, semestre_corr=curso.semestre, cod_curso=curso.cod_curso, nro_secc=0)
            db.session.add(hc)
            db.session.flush()
        cupo = max(5, min(80, ps.cupo or 30))
        s = HorarioDCSeccion(
            id_seccion=nuevo, id_horario=cab.id_horario, semestre_corr=curso.semestre, cod_curso=curso.cod_curso, cod_seccion=ps.cod_seccion,
            turno=turno, dia_teoria=limpias[0][0], hora_inicio=_hora(limpias[0][1]), hora_fin=_hora(limpias[0][2]),
            aula=SIN_ASIGNAR, docente=SIN_ASIGNAR, cupo_maximo=cupo, cupo_disponible=cupo, estado_docente="pendiente",
        )
        db.session.add(s)
        db.session.flush()
        aplicar_sesiones(s, limpias)
        hc.nro_secc = (hc.nro_secc or 0) + 1
        ocupadas.add((ps.cod_curso, ps.cod_seccion))
        nuevo += 1
        creadas += 1

    registrar(proceso, user, f"Aplicó los horarios de la plantilla «{plantilla.nombre}»: {creadas} secciones creadas")
    extra = f" ({len(ajustadas)} con el turno corregido)" if ajustadas else ""
    return creadas, omitidas + ajustadas, f"Se crearon {creadas} secciones desde «{plantilla.nombre}»{extra}."


def turno_que_encaja(turno, limpias):
    """El turno de la plantilla si las horas caben en él; si no, el primer turno donde sí caben
    (las plantillas antiguas pueden tener el turno mal anotado). Si no cabe en ninguno, el error del original."""
    for t in [turno] + [x for x in ("M", "T", "N") if x != turno]:
        try:
            verificar_turno(t, limpias)
            return t
        except ApiError as err:
            if t == turno:
                primero = err
    raise primero


def aplicar_docentes(periodo, proceso, plantilla, sobrescribir, user):
    """Director · fase 2 (o 3 a 6 solo para secciones «Docente por asignar»): asigna los docentes de la plantilla."""
    cursos = cursos_del_plan()
    origen = {(ps.cod_curso, ps.cod_seccion): ps for ps in plantilla.secciones}
    todas = secciones_periodo(periodo)
    solo_vacias = proceso.fase != 2 or not sobrescribir
    asignadas, omitidas = 0, []
    for s in todas:
        ps = origen.get((s.cod_curso, s.cod_seccion))
        if not ps or not ps.id_docente:
            continue
        etiqueta = f"{nombre_curso(cursos, s.cod_curso)} ({s.cod_seccion})"
        sin_docente = s.id_docente is None and (s.docente or SIN_ASIGNAR) == SIN_ASIGNAR
        if s.id_docente == ps.id_docente:
            continue
        if solo_vacias and not sin_docente:
            omitidas.append({"seccion": etiqueta, "motivo": f"Ya tiene docente ({s.docente})."})
            continue
        docente = db.session.get(Administrador, ps.id_docente)
        if not docente or docente.rol != "docente" or not docente.activo:
            omitidas.append({"seccion": etiqueta, "motivo": "El docente de la plantilla ya no está activo."})
            continue
        if not esta_habilitado(docente.id_admin, s.cod_curso):
            omitidas.append({"seccion": etiqueta, "motivo": f"{docente.nombre_docente} no está habilitado para este curso."})
            continue
        try:
            verificar_docente(s, docente.id_admin, todas)
        except ApiError as err:
            omitidas.append({"seccion": etiqueta, "motivo": f"{docente.nombre_docente}: {err.detail}"})
            continue
        aplicar_docente(s, docente)
        if proceso.fase >= 3:
            s.estado_docente = "pendiente" if proceso.fase == 4 else "confirmado"
        asignadas += 1
    db.session.flush()
    registrar(proceso, user, f"Aplicó los docentes de la plantilla «{plantilla.nombre}»: {asignadas} secciones")
    return asignadas, omitidas, f"Se asignaron docentes a {asignadas} secciones desde «{plantilla.nombre}»."


def aula_de_plantilla(ps, bloque):
    """Aula de la plantilla para un bloque: la de la sesión con el mismo día y hora o, si toda la sección
    usaba una sola aula, esa."""
    for x in ps.sesiones:
        if x.dia == bloque.dia and x.hora_inicio == bloque.hora_inicio and x.hora_fin == bloque.hora_fin and x.aula:
            return x.aula
    aulas = {x.aula for x in ps.sesiones}
    if len(aulas) == 1 and None not in aulas:
        return aulas.pop()
    return None


def aplicar_aulas(periodo, proceso, plantilla, sobrescribir, user):
    """Asistente · fase 3: asigna las aulas de la plantilla donde estén libres."""
    cursos = cursos_del_plan()
    origen = {(ps.cod_curso, ps.cod_seccion): ps for ps in plantilla.secciones}
    todas = secciones_periodo(periodo)
    asignadas, omitidas = 0, []
    for s in todas:
        ps = origen.get((s.cod_curso, s.cod_seccion))
        if not ps:
            continue
        etiqueta = f"{nombre_curso(cursos, s.cod_curso)} ({s.cod_seccion})"
        bloques = list(s.sesiones) or [None]
        for idx, b in enumerate(bloques):
            bloque = b or s.bloques()[0]
            actual = (b.aula if b else s.aula) or SIN_ASIGNAR
            if actual != SIN_ASIGNAR and not sobrescribir:
                continue
            aula = aula_de_plantilla(ps, bloque)
            if not aula:
                omitidas.append({"seccion": etiqueta, "motivo": f"La plantilla no tiene aula para el {DIAS.get(bloque.dia, bloque.dia)} de {hhmm(bloque.hora_inicio)} a {hhmm(bloque.hora_fin)}."})
                continue
            if aula == actual:
                continue
            try:
                verificar_aula(s, aula, todas, [bloque])
            except ApiError as err:
                omitidas.append({"seccion": etiqueta, "motivo": err.detail})
                continue
            aplicar_aula(s, aula, idx if b else None)
            asignadas += 1
    db.session.flush()
    registrar(proceso, user, f"Aplicó las aulas de la plantilla «{plantilla.nombre}»: {asignadas} sesiones")
    return asignadas, omitidas, f"Se asignaron aulas a {asignadas} sesiones de clase desde «{plantilla.nombre}»."


PARTE_DE_ROL = {"jefe": "horarios", "director": "docentes", "asistente": "aulas"}


def marcar_ruta(proceso, plantilla, parte):
    """Recuerda la plantilla usada para sugerirla en las fases siguientes. Si el Jefe elige otra, la ruta empieza de nuevo."""
    hechos = [] if parte == "horarios" or proceso.id_plantilla != plantilla.id else [x for x in (proceso.plantilla_pasos or "").split(",") if x]
    if parte not in hechos:
        hechos.append(parte)
    proceso.id_plantilla = plantilla.id
    proceso.plantilla_pasos = ",".join(hechos)


@bp.post("/proceso/<int:id_periodo>/plantillas/<int:id_plantilla>/aplicar")
@roles_required(*GESTORES)
def aplicar(id_periodo, id_plantilla):
    user = yo()
    periodo = periodo_o_404(id_periodo)
    proceso = obtener_proceso(periodo)
    plantilla = plantilla_o_404(id_plantilla)
    data = request.get_json(silent=True) or {}
    if plantilla.tipo_semestre != tipo_semestre(periodo):
        raise ApiError(
            "plantilla_incompatible",
            f"«{plantilla.nombre}» es de un {TIPOS_SEMESTRE[plantilla.tipo_semestre].split(':')[0].lower()} y {periodo.cod_per_acad} dicta otros ciclos. "
            "Elige una plantilla del mismo tipo de semestre.",
            409,
        )
    rol, fase = user.rol, proceso.fase
    if rol == "jefe" and fase == 1:
        hechas, omitidas, mensaje = aplicar_horarios(periodo, proceso, plantilla, bool(data.get("reemplazar")), user)
    elif rol == "director" and 2 <= fase <= 6:
        hechas, omitidas, mensaje = aplicar_docentes(periodo, proceso, plantilla, bool(data.get("sobrescribir")), user)
    elif rol == "asistente" and fase == 3:
        hechas, omitidas, mensaje = aplicar_aulas(periodo, proceso, plantilla, bool(data.get("sobrescribir")), user)
    else:
        fases = {"jefe": "1 (horarios)", "director": "2 (docentes)", "asistente": "3 (aulas)"}
        raise ApiError("fase_incorrecta", f"Solo puedes aplicar una plantilla en la fase {fases.get(rol, '?')}. Ahora estamos en la fase {fase}.", 409)
    marcar_ruta(proceso, plantilla, PARTE_DE_ROL[rol])
    db.session.commit()
    return jsonify(message=mensaje, aplicadas=hechas, omitidas=omitidas)


# ---------------------------------------------------------------------------
# Docentes habilitados por curso
# ---------------------------------------------------------------------------
def secciones_abiertas_por_docente():
    """{(id_docente, cod_curso): [períodos]} de las secciones en períodos que aún no se cierran.
    Una habilitación en uso no se puede quitar (lo mismo exige el trigger trg_proteger_habilitacion)."""
    fac, esc, pe = PLAN_SISTEMAS
    filas = (
        db.session.query(HorarioDCSeccion.id_docente, HorarioDCSeccion.cod_curso, HorarioCab.cod_per_acad)
        .join(HorarioCab, HorarioCab.id_horario == HorarioDCSeccion.id_horario)
        .join(PeriodoAcademico, PeriodoAcademico.cod_per_acad == HorarioCab.cod_per_acad)
        .outerjoin(ProcesoHorario, ProcesoHorario.id_periodo == PeriodoAcademico.unique_id)
        .filter(
            HorarioDCSeccion.id_docente.isnot(None),
            HorarioCab.cod_fac == fac, HorarioCab.cod_esc == esc, HorarioCab.corr_pe == pe,
            PeriodoAcademico.estado.notin_(("cerrado", "historico")),
            db.func.coalesce(ProcesoHorario.fase, 1) < 7,
        )
        .all()
    )
    uso = {}
    for id_docente, cod_curso, cod_per in filas:
        uso.setdefault((id_docente, cod_curso), set()).add(cod_per)
    return uso


def docente_habilitaciones_dict(d, habilitados, uso):
    cursos = sorted(habilitados.get(d.id_admin, ()))
    return {
        **d.to_dict(),
        "nombre_docente": d.nombre_docente,
        "cursos": cursos,
        "en_uso": {str(c): sorted(uso[(d.id_admin, c)]) for c in cursos if (d.id_admin, c) in uso},
    }


@bp.get("/habilitaciones")
@roles_required("jefe", "director", "asistente", "admin")
def habilitaciones():
    user = yo()
    habilitados = cursos_habilitados()
    uso = secciones_abiertas_por_docente()
    docentes = Administrador.query.filter_by(rol="docente", activo=True).order_by(Administrador.apellidos, Administrador.nombres).all()
    cursos = sorted(cursos_del_plan().values(), key=lambda c: (c.semestre, c.den_curso))
    return jsonify(
        docentes=[docente_habilitaciones_dict(d, habilitados, uso) for d in docentes],
        cursos=[c.to_dict() for c in cursos],
        puede_editar=user.rol in EDITAN_HABILITACIONES,
    )


@bp.put("/habilitaciones/<int:id_docente>")
@roles_required(*EDITAN_HABILITACIONES)
def guardar_habilitaciones(id_docente):
    """Reemplaza la lista de cursos que el docente puede dictar."""
    user = yo()
    docente = Administrador.query.filter_by(id_admin=id_docente, rol="docente").first()
    if not docente:
        raise ApiError("docente_no_encontrado", "El docente no existe.", 404)
    pedidos = (request.get_json(silent=True) or {}).get("cursos")
    if not isinstance(pedidos, list):
        raise ApiError("datos_invalidos", "Envía la lista de cursos habilitados.", 400)
    cursos = cursos_del_plan()
    nuevos = {entero(c, "cursos") for c in pedidos}
    desconocidos = nuevos - set(cursos)
    if desconocidos:
        raise ApiError("curso_no_encontrado", f"Cursos que no están en el plan: {', '.join(map(str, sorted(desconocidos)))}.", 400)
    actuales = cursos_habilitados().get(id_docente, set())
    quitar, agregar = actuales - nuevos, nuevos - actuales

    uso = secciones_abiertas_por_docente()
    bloqueados = [f"{cursos[c].den_curso} ({', '.join(sorted(uso[(id_docente, c)]))})" for c in sorted(quitar) if (id_docente, c) in uso and c in cursos]
    if bloqueados:
        raise ApiError(
            "habilitacion_en_uso",
            f"{docente.nombre_docente} dicta estos cursos en un período abierto y no se pueden quitar: {'; '.join(bloqueados)}. Reasigna esas secciones primero.",
            409,
        )
    fac, esc, pe = PLAN_SISTEMAS
    if quitar:
        # En PostgreSQL el trigger trg_proteger_habilitacion vuelve a comprobar que no estén en uso
        for fila in DocenteCurso.query.filter(
            DocenteCurso.id_docente == id_docente, DocenteCurso.cod_fac == fac, DocenteCurso.cod_esc == esc,
            DocenteCurso.corr_pe == pe, DocenteCurso.cod_curso.in_(quitar),
        ).all():
            db.session.delete(fila)
    for c in agregar:
        db.session.add(DocenteCurso(id_docente=id_docente, cod_fac=fac, cod_esc=esc, corr_pe=pe, cod_curso=c, id_otorgado_por=user.id_admin, creado_en=datetime.utcnow()))
    db.session.commit()
    return jsonify(
        docente=docente_habilitaciones_dict(docente, cursos_habilitados(), secciones_abiertas_por_docente()),
        message=f"{docente.nombre_docente}: {len(nuevos)} cursos habilitados ({len(agregar)} agregados, {len(quitar)} quitados).",
    )

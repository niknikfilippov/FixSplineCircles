"""
FixSplineCircles — Fusion 360 Add-in
-------------------------------------
Добавляет кнопку «Fix Spline Circles» в панель SKETCH.
При нажатии заменяет все SketchControlPointSpline-окружности
в активном скетче на настоящие SketchCircle объекты.

Защита от ложных замен:
  - circle fit RMS/radius < CIRCLE_FIT_TOLERANCE
  - угловое покрытие группы дуг >= FULL_CIRCLE_DEGREES (настоящие дуги не трогаем)
"""

import adsk.core
import adsk.fusion
import math
import traceback

# ── Настройки ──────────────────────────────────────────────────────────────
CIRCLE_FIT_TOLERANCE = 0.01   # макс. RMS/radius
ENDPOINT_TOLERANCE   = 0.05   # макс. расстояние между «общими» точками (см)
SAMPLE_COUNT         = 72     # точек сэмплирования на сплайн
FULL_CIRCLE_DEGREES  = 340.0  # мин. угловое покрытие для замены группы дуг
# ───────────────────────────────────────────────────────────────────────────

CMD_ID      = 'FixSplineCircles_cmd'
CMD_NAME    = 'Fix Spline Circles'
CMD_TOOLTIP = 'Заменяет DXF-сплайны, образующие окружности, на настоящие SketchCircle'
PANEL_ID    = 'SketchPanel'     # панель Sketch на вкладке Solid/Design
TOOLBAR_ID  = 'SketchPanel'

_handlers = []   # держим обработчики живыми


# ══════════════════════════════════════════════════════════════════════════
#  Геометрия
# ══════════════════════════════════════════════════════════════════════════

def fit_circle(points):
    n = len(points)
    if n < 4:
        return None
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    u = [(p[0] - mx, p[1] - my) for p in points]
    suu  = sum(p[0]**2 for p in u);  svv  = sum(p[1]**2 for p in u)
    suv  = sum(p[0]*p[1] for p in u)
    suuu = sum(p[0]**3 for p in u);  svvv = sum(p[1]**3 for p in u)
    suvv = sum(p[0]*p[1]**2 for p in u); svuu = sum(p[1]*p[0]**2 for p in u)
    det = suu*svv - suv*suv
    if abs(det) < 1e-20:
        return None
    uc = (((suuu+suvv)/2)*svv - ((svvv+svuu)/2)*suv) / det
    vc = (suu*((svvv+svuu)/2) - suv*((suuu+suvv)/2)) / det
    cx = uc+mx;  cy = vc+my
    r  = math.sqrt(uc**2 + vc**2 + (suu+svv)/n)
    if r < 1e-8:
        return None
    rms = math.sqrt(sum((math.sqrt((p[0]-cx)**2+(p[1]-cy)**2)-r)**2 for p in points)/n)
    return cx, cy, r, rms


def angular_coverage(points, cx, cy):
    angles = sorted(math.degrees(math.atan2(p[1]-cy, p[0]-cx)) for p in points)
    n = len(angles)
    if n < 2:
        return 0.0
    gaps = [(angles[(i+1) % n] - angles[i]) % 360.0 for i in range(n)]
    return 360.0 - max(gaps)


def sample_spline(sp):
    ev = sp.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    if not ok:
        return []
    params = [t0 + (t1-t0)*k/SAMPLE_COUNT for k in range(SAMPLE_COUNT+1)]
    ok2, pts3d = ev.getPointsAtParameters(params)
    if not ok2:
        return []
    return [(p.x, p.y) for p in pts3d]


def group_arc_segments(open_splines):
    n = len(open_splines)
    endpoints = []
    for sp, _ in open_splines:
        s = sp.startSketchPoint.geometry
        e = sp.endSketchPoint.geometry
        endpoints.append((s.x, s.y, e.x, e.y))
    used = [False]*n
    components = []
    for i in range(n):
        if used[i]:
            continue
        comp = [i];  used[i] = True;  changed = True
        while changed:
            changed = False
            for j in range(n):
                if used[j]:
                    continue
                sj, ej = endpoints[j][:2], endpoints[j][2:]
                for k in comp:
                    sk, ek = endpoints[k][:2], endpoints[k][2:]
                    if any(math.sqrt((a-c)**2+(b-d)**2) < ENDPOINT_TOLERANCE
                           for a,b in [sj,ej] for c,d in [sk,ek]):
                        comp.append(j);  used[j]=True;  changed=True;  break
        components.append(comp)
    return components


# ══════════════════════════════════════════════════════════════════════════
#  Основная логика замены
# ══════════════════════════════════════════════════════════════════════════

def fix_circles_in_sketch(sketch):
    splines_col = sketch.sketchCurves.sketchControlPointSplines
    circles_api = sketch.sketchCurves.sketchCircles

    if splines_col.count == 0:
        return 0, 0, 0

    closed_candidates = []
    open_splines      = []

    for i in range(splines_col.count):
        sp  = splines_col.item(i)
        s   = sp.startSketchPoint.geometry
        e   = sp.endSketchPoint.geometry
        pts = sample_spline(sp)
        if not pts:
            continue
        dist = math.sqrt((s.x-e.x)**2 + (s.y-e.y)**2)
        if dist < ENDPOINT_TOLERANCE:
            closed_candidates.append((sp, pts))
        else:
            open_splines.append((sp, pts))

    replaced = 0
    skipped  = 0

    # Шаг 1: замкнутые сплайны
    to_replace = []
    for sp, pts in closed_candidates:
        res = fit_circle(pts)
        if res is None:
            skipped += 1;  continue
        cx, cy, r, rms = res
        if rms/r > CIRCLE_FIT_TOLERANCE:
            skipped += 1;  continue
        to_replace.append((sp, cx, cy, r))

    for sp, cx, cy, r in to_replace:
        sp.deleteMe()
        circles_api.addByCenterRadius(adsk.core.Point3D.create(cx, cy, 0), r)
        replaced += 1

    # Шаг 2: группы открытых дуг
    if open_splines:
        for group_indices in group_arc_segments(open_splines):
            all_pts = []
            for idx in group_indices:
                all_pts.extend(open_splines[idx][1])
            res = fit_circle(all_pts)
            if res is None:
                skipped += 1;  continue
            cx, cy, r, rms = res
            if rms/r > CIRCLE_FIT_TOLERANCE:
                skipped += 1;  continue
            if angular_coverage(all_pts, cx, cy) < FULL_CIRCLE_DEGREES:
                skipped += 1;  continue
            for idx in group_indices:
                open_splines[idx][0].deleteMe()
            circles_api.addByCenterRadius(adsk.core.Point3D.create(cx, cy, 0), r)
            replaced += 1

    total = sketch.sketchCurves.sketchCircles.count
    return replaced, skipped, total


# ══════════════════════════════════════════════════════════════════════════
#  Обработчики команды
# ══════════════════════════════════════════════════════════════════════════

class CommandExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        ui = None
        try:
            app    = adsk.core.Application.get()
            ui     = app.userInterface
            design = adsk.fusion.Design.cast(app.activeProduct)

            sketch = None
            edit_obj = design.activeEditObject
            if isinstance(edit_obj, adsk.fusion.Sketch):
                sketch = edit_obj
            else:
                root = design.rootComponent
                if root.sketches.count > 0:
                    sketch = root.sketches.item(0)

            if sketch is None:
                ui.messageBox('Скетч не найден. Откройте скетч и запустите снова.')
                return

            replaced, skipped, total = fix_circles_in_sketch(sketch)
            ui.messageBox(
                f'Готово!\n\n'
                f'Заменено окружностей:              {replaced}\n'
                f'Пропущено (дуги / не окружности): {skipped}\n'
                f'Итого SketchCircle в скетче:       {total}'
            )
        except Exception:
            if ui:
                ui.messageBox(f'Ошибка:\n{traceback.format_exc()}')


class CommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            cmd = args.command
            on_execute = CommandExecuteHandler()
            cmd.execute.add(on_execute)
            _handlers.append(on_execute)
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(
                f'Ошибка создания команды:\n{traceback.format_exc()}'
            )


# ══════════════════════════════════════════════════════════════════════════
#  Lifecycle аддина
# ══════════════════════════════════════════════════════════════════════════

def run(context):
    ui = None
    try:
        app = adsk.core.Application.get()
        ui  = app.userInterface

        # Удалить старую команду если осталась с прошлого запуска
        old_cmd = ui.commandDefinitions.itemById(CMD_ID)
        if old_cmd:
            old_cmd.deleteMe()

        cmd_def = ui.commandDefinitions.addButtonDefinition(
            CMD_ID, CMD_NAME, CMD_TOOLTIP
        )

        on_created = CommandCreatedHandler()
        cmd_def.commandCreated.add(on_created)
        _handlers.append(on_created)

        # Добавить кнопку в панель Sketch
        panel = ui.allToolbarPanels.itemById(PANEL_ID)
        if panel:
            panel.controls.addCommand(cmd_def)
        else:
            # Fallback: добавить в QAT (быстрый доступ)
            ui.toolbars.itemById('QAT').controls.addCommand(cmd_def)

    except Exception:
        if ui:
            ui.messageBox(f'Ошибка запуска аддина:\n{traceback.format_exc()}')


def stop(context):
    ui = None
    try:
        app = adsk.core.Application.get()
        ui  = app.userInterface

        # Убрать кнопку из панели
        panel = ui.allToolbarPanels.itemById(PANEL_ID)
        if panel:
            ctrl = panel.controls.itemById(CMD_ID)
            if ctrl:
                ctrl.deleteMe()

        # Удалить определение команды
        cmd_def = ui.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()

        _handlers.clear()

    except Exception:
        if ui:
            ui.messageBox(f'Ошибка остановки аддина:\n{traceback.format_exc()}')

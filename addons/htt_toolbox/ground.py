"""Ground meshes on a horizontal plane using removable world-Z offsets."""
import math
import re
import uuid

import bpy
import numpy as np
from bpy.types import Operator, Panel

_STATIC = '_htt_ground_static_v1'
_MOTION = '_htt_ground_motion_v1'
_TAG = '_htt_ground_offset_v1'
_EPS = 1e-6
_FOOT = re.compile(r'足首|足先|足指|つま先|つまさき|爪先|脚踝|腳踝|脚掌|腳掌|脚尖|腳尖|脚趾|腳趾|左脚$|右脚$|左腳$|右腳$|foot|toe|ankle', re.I)


def _owner(obj):
    if obj.type != 'MESH':
        return obj
    return obj.find_armature() or next((o for o in _ancestors(obj) if o.type == 'ARMATURE'), obj)


def _ancestors(obj):
    while obj.parent:
        obj = obj.parent
        yield obj


def selected_models(context):
    models = [o for o in context.selected_objects if o.type in {'ARMATURE', 'MESH'}]
    if not models:
        # MMD tools frequently exposes an empty as the model's selection root.
        for obj in context.selected_objects:
            if obj.type == 'EMPTY':
                rigs = [child for child in obj.children_recursive if child.type == 'ARMATURE']
                if len(rigs) == 1:
                    models.append(rigs[0])
    return models


def _roots(context):
    if context.mode == 'POSE' and context.object:
        return [context.object]
    chosen = {_owner(o) for o in selected_models(context)}
    return [obj for obj in chosen if not chosen.intersection(_ancestors(obj))]


def is_offset(constraint):
    return (constraint.type == 'COPY_LOCATION' and constraint.target is not None
            and _TAG in constraint.target)


def _group(root, context):
    if root.type == 'ARMATURE':
        bound = [o for o in context.scene.objects if o.type == 'MESH' and _owner(o) == root]
        # A modifier without object parenting does not move the skin when
        # the rig is translated. Offset these roots in sync with the rig.
        family = set(bound) | {root}
        movers = [root] + [o for o in bound if not family.intersection(_ancestors(o))]
        if any(o in family for o in _ancestors(root)):
            raise ValueError("骨架父级也是绑定网格，请先检查层级")
        meshes = [o for o in bound if o.visible_get(view_layer=context.view_layer)]
    else:
        movers, meshes = [root], [root]
        meshes.extend(o for o in root.children_recursive
                      if o.type == 'MESH' and o.visible_get() and _owner(o) == o)
    if not meshes:
        raise ValueError("找不到可见的绑定网格")
    if any(not o.is_editable or o.lock_location[2] or (o.rigid_body and o.rigid_body.type == 'ACTIVE')
           for o in movers):
        raise ValueError("对象只读、锁定 Z 或由刚体控制")
    return movers, meshes


def _foot_vertices(mesh, groups):
    return np.fromiter((v.index for v in mesh.vertices
                        if any(g.group in groups and g.weight >= 0.1 for g in v.groups)),
                       dtype=np.int32)


class _Surface:
    def __init__(self, root, meshes, auto):
        self.meshes = meshes
        self.groups = {}
        self.rigid_feet = set()
        self.cached = {}
        self.buffer = {}
        if auto and root.type == 'ARMATURE':
            names = {b.name for b in root.data.bones if b.use_deform and _FOOT.search(b.name)}
            for obj in meshes:
                if obj.parent == root and obj.parent_type == 'BONE' and obj.parent_bone in names:
                    self.rigid_feet.add(obj)
                    continue
                groups = {g.index for g in obj.vertex_groups if g.name in names}
                if not groups:
                    continue
                self.groups[obj] = groups
                if all(mod.type in {'ARMATURE', 'CORRECTIVE_SMOOTH', 'SMOOTH', 'LATTICE', 'MESH_DEFORM',
                                    'SURFACE_DEFORM', 'CAST', 'DISPLACE', 'SIMPLE_DEFORM', 'WARP'}
                       for mod in obj.modifiers if mod.show_viewport):
                    self.cached[obj] = _foot_vertices(obj.data, groups)
        self.used_feet = False

    def lowest(self, graph):
        lowest = feet = math.inf
        for obj in self.meshes:
            evaluated = obj.evaluated_get(graph)
            mesh = evaluated.data
            size = len(mesh.vertices)
            if not size:
                continue
            coords = self.buffer.get(obj)
            if coords is None or len(coords) != size:
                coords = self.buffer[obj] = np.empty((size, 3), dtype=np.float32)
            mesh.vertices.foreach_get("co", coords.ravel())
            a, b, c, z = evaluated.matrix_world[2]
            # World height must be measured from deformed geometry, not the
            # transformed corners of an axis-aligned local bounding box.
            heights = coords[:, 0]*a + coords[:, 1]*b + coords[:, 2]*c + z
            part_min = float(heights.min())
            lowest = min(lowest, part_min)
            if obj in self.rigid_feet:
                feet = min(feet, part_min)
            elif obj in self.groups:
                indices = self.cached.get(obj)
                if indices is None or size != len(obj.data.vertices):
                    indices = _foot_vertices(mesh, self.groups[obj])
                if indices.size:
                    feet = min(feet, float(heights[indices].min()))
        self.used_feet = math.isfinite(feet)
        value = feet if self.used_feet else lowest
        if not math.isfinite(value):
            raise ValueError("没有可用的网格顶点")
        return value


def _curve(ctrl, start, values):
    from . import _action_fcurves
    # Fence both ends with zero so only the sampled range is affected.
    ctrl.keyframe_insert(data_path='location', index=2, frame=start-1)
    action = ctrl.animation_data.action
    action.name = "HTT 贴地修正"
    action[_TAG] = ctrl[_TAG]
    curve = next(fc for fc in _action_fcurves(action) if fc.data_path == 'location' and fc.array_index == 2)
    coords = [(start-1, 0.0)]
    for i, lift in enumerate(values):
        if lift or (i and values[i-1]) or (i+1 < len(values) and values[i+1]):
            coords.append((start+i, lift))
    coords.append((start+len(values), 0.0))
    curve.keyframe_points.add(len(coords)-1)
    curve.keyframe_points.foreach_set('co', np.asarray(coords, dtype=np.float32).ravel())
    for p in curve.keyframe_points:
        p.interpolation = 'LINEAR'
    curve.update()


def _cleanup(ctrl):
    # Keep a shared helper if a user has copied its owner or wired it elsewhere.
    if ctrl.users > 1 or ctrl.children or ctrl.constraints or ctrl.parent or any(
            owner != ctrl and not isinstance(owner, (bpy.types.Scene, bpy.types.Collection))
            for owner in bpy.data.user_map(subset=[ctrl]).get(ctrl, ())):
        return
    action = ctrl.animation_data.action if ctrl.animation_data else None
    token = ctrl.get(_TAG)
    bpy.data.objects.remove(ctrl, do_unlink=True)
    if action and not action.users and token and action.get(_TAG) == token:
        bpy.data.actions.remove(action)


def _install(scene, root, movers, values, start=None):
    key = _STATIC if start is None else _MOTION
    token = uuid.uuid4().hex
    ctrl = bpy.data.objects.new('HTT 贴地 · ' + root.name, None)
    attached = []
    try:
        ctrl[_TAG] = token
        scene.collection.objects.link(ctrl)
        ctrl.hide_viewport = ctrl.hide_render = ctrl.hide_select = True
        if start is None:
            ctrl.location.z = values[0]
        else:
            _curve(ctrl, start, values)
        for obj in movers:
            con = obj.constraints.new('COPY_LOCATION')
            attached.append((obj, con))
            con.name = ("HTT 贴地 " if key == _STATIC else "HTT 防穿地 ") + token[:10]
            con.target = ctrl
            con.use_x = con.use_y = False
            con.use_z = con.use_offset = True
            con.owner_space = con.target_space = 'WORLD'
        root[key] = {'ctrl': ctrl, 'token': token, 'constraints': {
            str(i): {'name': con.name, **({'obj': o} if o != root else {})}
            for i, (o, con) in enumerate(attached)}}
    except Exception:
        for obj, con in reversed(attached):
            obj.constraints.remove(con)
        _cleanup(ctrl)
        raise


def _restore(root, key):
    record = root[key]
    ctrl = record.get("ctrl")
    if not ctrl or ctrl.type != 'EMPTY' or ctrl.get(_TAG) != record.get("token"):
        raise ValueError("贴地辅助对象缺失或已替换，请检查约束")
    targets = []
    for item in record['constraints'].values():
        obj = root if "obj" not in item else item.get("obj")
        if not obj:
            continue
        if obj != root and _owner(obj) != root:
            raise ValueError("外部绑定网格已改绑，请检查后再恢复")
        con = obj.constraints.get(item['name'])
        if (not obj.is_editable or not con or con.type != 'COPY_LOCATION' or con.target != ctrl
                or con.use_x or con.use_y or not con.use_z or not con.use_offset
                or con.target_space != 'WORLD' or con.owner_space != 'WORLD'):
            raise ValueError("贴地约束已更改，请检查后再恢复")
        targets.append((obj, con))
    for obj, con in targets:
        obj.constraints.remove(con)
    del root[key]
    _cleanup(ctrl)


def _plan(context, motion):
    settings = context.scene.htt_toolbox
    groups, notes = [], []
    for root in _roots(context):
        try:
            if _MOTION in root or (not motion and _STATIC in root):
                raise ValueError("已有贴地记录，重新计算前请先恢复")
            movers, meshes = _group(root, context)
            if any(set(movers).intersection(other[1]) for other in groups):
                raise ValueError("同一层级已处理")
            groups.append((root, movers, _Surface(root, meshes, settings.ground_part == 'AUTO'), []))
        except ValueError as exc:
            notes.append(f"{root.name} · {exc}")
    return groups, notes


def _result(op, settings, message, notes, count):
    if notes:
        message += "\n" + notes[0]
        if len(notes) > 1:
            message += f"\n另有 {len(notes)-1} 条提示，详见控制台"
            print("[HTT] " + "\n[HTT] ".join(notes))
    settings.ground_status = message
    op.report({'WARNING'} if notes or not count else {'INFO'}, message.replace('\n', '。'))
    return {'FINISHED'} if count else {'CANCELLED'}


def _label(groups):
    return "按脚底" if all(g[2].used_feet for g in groups) else (
        "按模型最低点" if not any(g[2].used_feet for g in groups) else "按脚底或模型最低点")


class HTT_OT_ground_cursor(Operator):
    bl_idname = "htt_toolbox.ground_from_cursor"
    bl_label = "取游标高度"
    bl_description = "先用 3D 游标点舞台表面，再读取游标世界 Z 作为水平地面高度，不移动模型"
    bl_options = {'UNDO'}

    def execute(self, context):
        context.scene.htt_toolbox.ground_height = context.scene.cursor.location.z
        return {'FINISHED'}


class HTT_OT_ground_selected(Operator):
    bl_idname = 'htt_toolbox.ground_selected'
    bl_label = "一键贴地"
    bl_description = "选网格或骨架，按当前帧最低点上下平移整个模型。固定偏移作用于所有帧，不改原动作，可恢复"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'POSE'}

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        groups, notes = _plan(context, False)
        count = 0
        graph = context.evaluated_depsgraph_get()
        for root, movers, surface, _ in groups:
            try:
                dz = settings.ground_height - surface.lowest(graph)
                if abs(dz) <= _EPS:
                    notes.append(f"{root.name} 已在地面")
                    continue
                _install(scene, root, movers, [dz])
                count += 1
            except (ValueError, RuntimeError, TypeError) as exc:
                notes.append(f"{root.name} · {exc}")
        context.view_layer.update()
        msg = f"{_label(groups)}贴地 {count} 个模型" if groups else (
            "没有可贴地的对象" if notes else "请选网格或人物骨架")
        return _result(self, settings, msg, notes, count)


class HTT_OT_correct_ground_motion(Operator):
    bl_idname = 'htt_toolbox.correct_ground_motion'
    bl_label = "修正穿地"
    bl_description = "选骨架或模型，逐帧扫描场景范围。只给穿地帧增加整体向上偏移，保留跳跃。不改原动作，可恢复，Esc 取消"
    bl_options = {'UNDO', 'BLOCKING'}
    _timer = None

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'POSE'}

    def _finish(self, context, aborted=False):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        try:
            self._scene.frame_set(self._frame, subframe=self._subframe)
            if aborted:
                self._scene.htt_toolbox.ground_status = "已取消，未添加动画修正"
        except ReferenceError:
            pass

    def cancel(self, context):
        self._finish(context, True)

    def modal(self, context, event):
        if event.type == 'ESC' or context.scene != self._scene or context.view_layer != self._layer:
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        return self._step(context)

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        self._groups, self._notes = _plan(context, True)
        if not self._groups:
            return _result(self, settings, "没有可修正的对象" if self._notes else "请先选人物骨架或网格", self._notes, 0)
        self._height = settings.ground_height
        self._scene, self._layer = scene, context.view_layer
        self._frame, self._subframe = scene.frame_current, scene.frame_subframe
        self._start, self._end = scene.frame_start, scene.frame_end
        if self._end < self._start:
            self.report({'WARNING'}, "请检查场景起止帧")
            return {'CANCELLED'}
        self._next = self._start
        if not bpy.app.background:
            self._timer = context.window_manager.event_timer_add(0.015, window=context.window)
            context.window_manager.modal_handler_add(self)
            settings.ground_status = f"准备检查 {self._start}–{self._end} 帧，Esc 取消"
            return {'RUNNING_MODAL'}
        return self._step(context)

    def _step(self, context):
        scene = self._scene
        try:
            while self._next <= self._end:
                scene.frame_set(self._next)
                graph = context.evaluated_depsgraph_get()
                for _, _, surface, values in self._groups:
                    distance = self._height - surface.lowest(graph)
                    values.append(distance if distance > _EPS else 0.0)
                self._next += 1
                if self._timer is not None and self._next <= self._end:
                    scene.htt_toolbox.ground_status = f"检查 {self._next-1}/{self._end} 帧，Esc 取消"
                    if context.area:
                        context.area.tag_redraw()
                    return {'RUNNING_MODAL'}
        except (ValueError, RuntimeError, ReferenceError, TypeError, IndexError) as exc:
            self.cancel(context)
            self.report({'WARNING'}, f"已中止，未写入修正。{exc}")
            return {'CANCELLED'}

        count = 0
        corrected = set()
        try:
            for root, movers, surface, values in self._groups:
                if not any(values):
                    continue
                try:
                    _install(scene, root, movers, values, self._start)
                    corrected.update(self._start+i for i, dz in enumerate(values) if dz)
                    count += 1
                except (ValueError, RuntimeError, TypeError) as exc:
                    self._notes.append(f"{root.name} · {exc}")
        finally:
            self._finish(context)
        result = (f"修正 {count} 个模型，涉及 {len(corrected)} 帧" if count or self._notes else "没有检测到穿地")
        message = f"{self._start}–{self._end} 帧 · {_label(self._groups)}\n{result}"
        return _result(self, scene.htt_toolbox, message, self._notes, count)


class HTT_OT_restore_ground(Operator):
    bl_idname = 'htt_toolbox.restore_ground'
    bl_label = "恢复贴地前"
    bl_description = "选人物或网格，移除本工具为其添加的固定贴地和动画防穿地修正。保留其他约束和原动作"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'POSE'}

    def execute(self, context):
        count, notes = 0, []
        for root in _roots(context):
            restored = False
            for key in (_MOTION, _STATIC):
                if key in root:
                    try:
                        _restore(root, key)
                        restored = True
                    except (ValueError, TypeError, RuntimeError, KeyError) as exc:
                        notes.append(f"{root.name} · {exc}")
            count += int(restored)
        context.view_layer.update()
        return _result(self, context.scene.htt_toolbox, f"已恢复 {count} 个模型" if count or notes else "所选模型没有贴地记录", notes, count)


class HTT_PT_ground(Panel):
    bl_label = "贴地与动画防穿地"
    bl_idname = "HTT_PT_ground"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_model_changes"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        settings = context.scene.htt_toolbox
        layout = self.layout
        layout.label(text="选人物骨架或物品 · 水平地面", icon='SNAP_FACE')
        layout.prop(settings, "ground_part", text="取点")
        row = layout.row(align=True)
        row.prop(settings, "ground_height", text="地面 Z")
        row.operator("htt_toolbox.ground_from_cursor")
        row = layout.row(align=True)
        row.operator("htt_toolbox.ground_selected")
        row.operator("htt_toolbox.restore_ground", icon='LOOP_BACK')
        layout.label(text="贴地按当前姿势整体升降", icon='INFO')
        layout.separator()
        layout.operator("htt_toolbox.correct_ground_motion", icon='ACTION')
        layout.label(text=f"仅抬高穿地帧 · {context.scene.frame_start}–{context.scene.frame_end}")
        for line in settings.ground_status.splitlines():
            layout.label(text=line)


classes = (HTT_OT_ground_cursor, HTT_OT_ground_selected, HTT_OT_correct_ground_motion, HTT_OT_restore_ground)

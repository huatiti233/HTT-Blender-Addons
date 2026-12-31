"""Aim directional lights at the evaluated character, without moving them."""
import re
import uuid

import bpy
from bpy.types import Operator
from mathutils import Quaternion, Vector

from .lighting import _animated
from .ground import selected_models, _owner


_FOLLOW = "_htt_bone_track_v1"
_ROTATIONS = {"rotation_euler", "rotation_quaternion", "rotation_axis_angle",
              "delta_rotation_euler", "delta_rotation_quaternion", "rotation_mode"}
_ALIASES = {
    'HEAD': ("頭", "头", "头部", "head", "mixamorighead", "defhead", "bip001head"),
    'UPPER': ("上半身2", "上半身２", "上半身", "胸部", "胸", "chest", "upperchest",
              "spine2", "spine002", "mixamorigspine2", "defspine003", "bip001spine2", "spine1"),
}


def _pick_bone(rig, part):
    if part == 'BONE':
        return rig.data.bones.active
    aliases = _ALIASES.get(part)
    if aliases:
        bones = {re.sub(r"[\s.:_-]", "", b.name.casefold()): b for b in rig.data.bones}
        return next((bones[n] for n in aliases if n in bones), None)


def _target(context, part, follow):
    targets = selected_models(context)
    entities = {_owner(obj) for obj in targets}
    if len(entities) != 1:
        raise ValueError("请同时选择灯光和一个人物的骨架或网格")
    obj = entities.pop()
    rig = obj if obj.type == 'ARMATURE' else None
    graph = context.evaluated_depsgraph_get()
    bone = _pick_bone(rig, part) if rig else None
    if bone:
        posed = rig.evaluated_get(graph)
        center = posed.pose.bones[bone.name].center
        return obj, bone.name, posed.matrix_world @ center
    if part == 'BONE' or follow:
        raise ValueError("请在姿态模式点选目标骨骼，回到物体模式后选“活动骨骼”")

    # Evaluated bounds include shape keys, armature deformation and modifiers.
    meshes = [obj] if not rig else [
        o for o in context.view_layer.objects
        if o.type == 'MESH' and (o in targets or o.visible_get()) and _owner(o) == rig
    ]
    points = []
    for mesh in meshes:
        evaluated = mesh.evaluated_get(graph)
        if evaluated.data.vertices:
            points.extend(evaluated.matrix_world @ Vector(p) for p in evaluated.bound_box)
    if not points and rig:
        posed = rig.evaluated_get(graph)
        points = [posed.matrix_world @ p for b in posed.pose.bones for p in (b.head, b.tail)]
    if not points:
        raise ValueError("目标没有可用的网格顶点或骨骼")
    fraction = {'CENTER': 0.5, 'UPPER': 0.7, 'HEAD': 0.9}[part]
    low, high = (Vector(tuple(func(axis) for axis in zip(*points))) for func in (min, max))
    center = (low + high) * 0.5
    center.z = low.z + fraction * (high.z - low.z)
    return obj, None, center


def _blocked(light, target):
    if light.data.type not in {'AREA', 'SPOT', 'SUN'}:
        return "点光没有朝向"
    if not light.is_editable:
        return "灯光只读"
    if any(light.lock_rotation) or (light.lock_rotations_4d and light.lock_rotation_w):
        return "旋转已锁定"
    if light.constraints or _FOLLOW in light:
        return "已有约束或跟随记录"
    if _animated(light, _ROTATIONS):
        return "旋转有动画或驱动"
    if abs(light.matrix_world.to_3x3().determinant()) == 0:
        return "灯光或父级存在零缩放"
    while target:
        if target == light:
            return "目标受该灯父级控制"
        target = target.parent
    return None


def _rotate(light, direction):
    # Express the desired world direction in the pre-rotation parent space.
    # The evaluated product includes bone parents and matrix_parent_inverse.
    basis = light.matrix_basis.to_3x3()
    desired = basis @ (light.matrix_world.to_3x3().inverted() @ direction)
    axis = Vector((0, 0, -1 if light.scale.z * light.delta_scale.z >= 0 else 1))
    mode = light.rotation_mode
    if mode == 'QUATERNION':
        old = light.rotation_quaternion.normalized()
        desired = light.delta_rotation_quaternion.inverted() @ desired
    elif mode == 'AXIS_ANGLE':
        angle, *vec = light.rotation_axis_angle
        old = Quaternion(vec, angle)
    else:
        old = light.rotation_euler.to_quaternion()
        desired = light.delta_rotation_euler.to_quaternion().inverted() @ desired
    # Shortest arc preserves roll for a rectangular light that already faces the subject.
    rotation = (old @ axis).rotation_difference(desired) @ old
    if mode == 'QUATERNION':
        light.rotation_quaternion = rotation
    elif mode == 'AXIS_ANGLE':
        vec, angle = rotation.to_axis_angle()
        light.rotation_axis_angle = (angle, *vec)
    else:
        light.rotation_euler = rotation.to_euler(light.rotation_mode, light.rotation_euler)


def _track(light, rig, name):
    # Constraints do not support ID properties. Remember the target as well
    # as the unique name so a user's same-name replacement is left alone.
    constraint = light.constraints.new('DAMPED_TRACK')
    try:
        constraint.name = "HTT 跟随 " + uuid.uuid4().hex[:10]
        constraint.target = rig
        constraint.subtarget = name
        constraint.head_tail = 0.5
        constraint.track_axis = 'TRACK_NEGATIVE_Z'
        light[_FOLLOW] = {"name": constraint.name, "rig": rig, "bone": name}
    except Exception:
        light.constraints.remove(constraint)
        raise


def _apply(operator, context, follow=False):
    lights = [o for o in context.selected_objects if o.type == 'LIGHT']
    if not lights:
        operator.report({'WARNING'}, "请同时选中目标和至少一盏聚光、面光或太阳灯")
        return {'CANCELLED'}
    part = context.scene.htt_toolbox.aim_part
    try:
        target, bone, point = _target(context, part, follow)
    except ValueError as exc:
        operator.report({'WARNING'}, str(exc))
        return {'CANCELLED'}
    skipped = []
    # Rotating a parent of a selected lamp would move the lamp in world space.
    parents = set()
    for light in lights:
        ancestor = light.parent
        while ancestor:
            parents.add(ancestor)
            ancestor = ancestor.parent
    for light in lights:
        reason = "另一个所选灯的父级" if light in parents else _blocked(light, target)
        direction = point - light.matrix_world.translation
        if not reason and direction.length < 1e-7:
            reason = "灯光与目标重合"
        if reason:
            skipped.append(f"{light.name}（{reason}）")
            continue
        try:
            if follow:
                _track(light, target, bone)
            else:
                _rotate(light, direction)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            skipped.append(f"{light.name}（{exc}）")
    count = len(lights) - len(skipped)
    if count:
        context.view_layer.update()
    message = f"{count} 盏灯已{'跟随' if follow else '对准'} {bone or target.name}" if count else "未修改灯光"
    if skipped:
        message += f"，跳过 {len(skipped)} 盏：" + "、".join(skipped[:3])
        if len(skipped) > 3:
            print("[HTT] 跳过灯光：" + "、".join(skipped))
    operator.report({'WARNING' if skipped else 'INFO'}, message)
    return {'FINISHED'} if count else {'CANCELLED'}


class HTT_OT_aim_lights(Operator):
    bl_idname = "htt_toolbox.aim_lights"
    bl_label = "对准人物"
    bl_description = "物体模式同时选择灯和人物骨架或网格，按当前帧对准。不移动灯、不插帧。上身和头部优先识别骨骼，未识别时按高度估算"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        return _apply(self, context)


class HTT_OT_follow_lights(Operator):
    bl_idname = "htt_toolbox.follow_lights"
    bl_label = "跟随骨骼"
    bl_description = "同时选择灯和人物，添加朝向目标骨骼中点的阻尼跟踪约束。灯位不变，不插帧。使用“停止跟随”移除"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and context.scene.htt_toolbox.aim_part != 'CENTER'

    def execute(self, context):
        return _apply(self, context, follow=True)


class HTT_OT_stop_follow_lights(Operator):
    bl_idname = "htt_toolbox.stop_follow_lights"
    bl_label = "停止跟随"
    bl_description = "选择跟随中的灯，仅移除 HTT 为其添加的跟随约束，恢复原朝向"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(
            o.type == 'LIGHT' and _FOLLOW in o for o in context.selected_objects)

    def execute(self, context):
        count = stale = 0
        for obj in context.selected_objects:
            if obj.type != 'LIGHT' or _FOLLOW not in obj or not obj.is_editable:
                continue
            record = obj[_FOLLOW]
            track = obj.constraints.get(record["name"])
            if (track and track.type == 'DAMPED_TRACK'
                    and track.target == record.get("rig") and track.subtarget == record["bone"]
                    and track.track_axis == 'TRACK_NEGATIVE_Z' and track.head_tail == 0.5):
                obj.constraints.remove(track)
                count += 1
            else:
                stale += 1
            del obj[_FOLLOW]
        context.view_layer.update()
        message = f"已移除 {count} 个跟随约束"
        if stale:
            message += f"，另有 {stale} 个约束丢失或已更改，仅清理记录，请手动检查"
        self.report({'WARNING'} if stale else {'INFO'}, message)
        return {'FINISHED'}


def draw(layout, context):
    box = layout.box()
    box.label(text="同时选人物和灯 · 仅调整方向", icon='LIGHT_SPOT')
    box.prop(context.scene.htt_toolbox, "aim_part", text="对准")
    box.operator("htt_toolbox.aim_lights", text="当前帧对准", icon='TRACKING')
    row = box.row(align=True)
    row.operator("htt_toolbox.follow_lights")
    row.operator("htt_toolbox.stop_follow_lights")


classes = (HTT_OT_aim_lights, HTT_OT_follow_lights, HTT_OT_stop_follow_lights)

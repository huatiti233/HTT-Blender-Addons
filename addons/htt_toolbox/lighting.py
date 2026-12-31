"""HTT 高光亮斑处理。恢复记录由 Blender 随对象保存，参与撤销。"""
import bpy
from bpy.types import Operator

_WALL = "_htt_wall_v1"
_LIGHT = "_htt_specular_v1"
_LINK = "_htt_receivers_v1"


def _animated(owner, paths):
    anim = owner.animation_data
    if not anim:
        return False
    if any(curve.data_path in paths for curve in anim.drivers):
        return True

    def strips(items):
        for strip in items:
            yield strip
            if strip.type == 'META':
                yield from strips(strip.strips)

    def has_keys(binding):
        action = getattr(binding, "action", None)
        if not action:
            return False
        slot = getattr(binding, 'action_slot', None)
        if slot is None or not getattr(action, 'layers', None):
            return any(fc.data_path in paths for fc in getattr(action, 'fcurves', ()))
        return any(fc.data_path in paths for layer in action.layers for strip in layer.strips
                   for bag in getattr(strip, 'channelbags', ()) if bag.slot_handle == slot.handle
                   for fc in bag.fcurves)

    return has_keys(anim) or any(has_keys(strip) for track in anim.nla_tracks for strip in strips(track.strips))


def _wall_sockets(material):
    tree = material.node_tree
    if not tree or (bpy.app.version < (5, 0, 0) and not material.use_nodes):
        return []
    pending = [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output]
    seen, sockets = set(), []
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if node.type == 'BSDF_PRINCIPLED' and not node.mute:
            metal = node.inputs['Metallic']
            if not metal.is_linked and metal.default_value >= 1:
                continue
            for key in ("Specular IOR Level", "Coat Weight"):
                socket = node.inputs.get(key)
                if socket and (socket.is_linked or socket.default_value > 0):
                    sockets.append(socket)
        else:
            for socket in node.inputs:
                if socket.type == 'SHADER' or node.type == 'REROUTE':
                    pending.extend(link.from_node for link in socket.links if link.is_valid and not link.is_muted)
    return sockets


def _wall_copy(material):
    sockets = _wall_sockets(material)
    if not sockets or _animated(material.node_tree, {s.path_from_id("default_value") for s in sockets}):
        return None
    copy = material.copy()
    copy.name = material.name + "_HTT_无高光"
    for socket in _wall_sockets(copy):
        for link in list(socket.links):
            copy.node_tree.links.remove(link)
        socket.default_value = 0.0
    return copy


def _restore_slot(slot, record):
    slot.material = record.get("previous")
    slot.link = record["link"]


def _remove_wall(obj, notes):
    if _WALL in obj:
        return "已有记录"
    copies, slots = {}, {}
    skipped = 0
    try:
        for index, slot in enumerate(obj.material_slots):
            original = slot.material
            if not original:
                continue
            if original not in copies:
                copies[original] = _wall_copy(original)
            copy = copies[original]
            if not copy:
                skipped += 1
                continue
            # Preserve both the mesh material and a dormant object override.
            mode = slot.link
            slot.link = 'OBJECT'
            record = {"link": mode, "copy": copy}
            if slot.material:
                record["previous"] = slot.material
            slots[str(index)] = record
            slot.material = copy
        if not slots:
            return "无可处理的非金属原理化高光，或高光由动画控制"
        obj[_WALL] = {"mesh": obj.data, "slots": slots}
    except Exception:
        for index, record in slots.items():
            _restore_slot(obj.material_slots[int(index)], record)
        for copy in copies.values():
            if copy and not copy.users:
                bpy.data.materials.remove(copy)
        raise
    if skipped:
        notes.append(f"另有 {skipped} 个材质槽不支持或已无高光")


def _restore_wall(obj):
    backup = obj[_WALL]
    if backup.get("mesh") != obj.data:
        return "网格已替换，保留恢复记录"
    changes = []
    for index, record in backup["slots"].items():
        pos = int(index)
        if pos >= len(obj.material_slots):
            return "材质槽数量有变，保留恢复记录"
        slot = obj.material_slots[pos]
        if (slot.link != 'OBJECT' or not slot.material or slot.material != record.get("copy")
                or (record["link"] == 'OBJECT' and not record.get("previous"))):
            return "材质已替换或原材质缺失，保留恢复记录"
        changes.append((slot, record))
    copies = {slot.material for slot, _ in changes}
    for slot, record in changes:
        _restore_slot(slot, record)
    del obj[_WALL]
    for copy in copies:
        if not copy.users:
            bpy.data.materials.remove(copy)


def _remove_light(obj):
    if _LIGHT in obj:
        return "已有记录"
    data = obj.data
    if _animated(data, {"specular_factor"}) or _animated(obj, {"visible_glossy"}):
        return "高光受关键帧或驱动控制，请先检查动画"
    if not obj.visible_glossy and not data.specular_factor:
        return "高光已经关闭"
    # Keep edits to an unshared light (energy, colour, etc.) on restore.
    shared = data.users > 1 or not data.is_editable
    backup = {"factor": data.specular_factor, "glossy": obj.visible_glossy}
    if shared:
        backup["original"] = data
        data = data.copy()
        data.name += "_HTT_无高光"
    backup["working"] = data
    try:
        obj[_LIGHT] = backup
        if shared:
            obj.data = data
        data.specular_factor = 0.0
        obj.visible_glossy = False
    except Exception:
        if _LIGHT in obj:
            del obj[_LIGHT]
        if shared:
            obj.data = backup["original"]
            if not data.users:
                bpy.data.lights.remove(data)
        else:
            data.specular_factor = backup["factor"]
        raise


def _restore_light(obj):
    backup = obj[_LIGHT]
    working = backup.get("working")
    if working != obj.data or ("original" in backup and not backup.get("original")):
        return "灯光数据已替换或原数据缺失，保留恢复记录"
    if "original" in backup:
        obj.data = backup["original"]
    else:
        # The object and its recovery record each hold one reference. If the
        # light was linked to another object afterwards, restore independently.
        if working.users > 2 and working.specular_factor != backup["factor"]:
            obj.data = working.copy()
        obj.data.specular_factor = backup["factor"]
    obj.visible_glossy = backup["glossy"]
    del obj[_LIGHT]
    if not working.users:
        bpy.data.lights.remove(working)


def _restore_link(obj):
    backup = obj[_LINK]
    working = backup.get("working")
    if (not working or working != obj.light_linking.receiver_collection
            or ("original" in backup and not backup.get("original"))):
        return "链接集合已替换或原集合缺失，保留恢复记录"
    obj.light_linking.receiver_collection = backup.get("original")
    del obj[_LINK]
    if not working.users:
        bpy.data.collections.remove(working)


def _batch(operator, context, kind, action, message, key=None):
    items = [o for o in context.selected_objects if o.type == kind and (not key or key in o)]
    if not items:
        operator.report({'WARNING'}, "请先选中有对应恢复记录的物体或灯光")
        return {'CANCELLED'}
    notes = []
    count = 0
    for obj in items:
        try:
            if not obj.is_editable:
                reason = "只读对象"
            elif action is _remove_wall:
                reason = action(obj, notes)
            else:
                reason = action(obj)
        except (AttributeError, ReferenceError, KeyError, RuntimeError, ValueError, TypeError) as exc:
            reason = str(exc)
        if reason:
            notes.append(f"{obj.name}：{reason}")
        else:
            count += 1
    result = message.format(count)
    if notes:
        result += "。" + notes[0]
        if len(notes) > 1:
            result += f"（共 {len(notes)} 条提示，详见控制台）"
            print("[HTT] " + "\n[HTT] ".join(notes))
    operator.report({'WARNING'} if notes else {'INFO'}, result)
    return {'FINISHED'} if count else {'CANCELLED'}


class HTT_OT_remove_selected_highlights(Operator):
    bl_idname = "htt_toolbox.remove_selected_highlights"
    bl_label = "去除所选物体高光（修改墙面）"
    bl_description = "选择网格，使用对象级材质副本关闭非金属原理化高光和涂层，不替换网格。可恢复原材质"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type == 'MESH' for o in context.selected_objects)

    def execute(self, context):
        return _batch(self, context, 'MESH', _remove_wall, "已调整 {} 个物体的原理化高光")


class HTT_OT_restore_selected_highlights(Operator):
    bl_idname = "htt_toolbox.restore_selected_highlights"
    bl_label = "恢复物体高光（修改墙面）"
    bl_description = "只恢复当前所选网格的原始材质和槽位绑定，保留网格编辑。副本上的修改不会合并到原材质"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(_WALL in o for o in context.selected_objects)

    def execute(self, context):
        return _batch(self, context, 'MESH', _restore_wall, "已恢复 {} 个物体的高光材质", _WALL)


class HTT_OT_remove_selected_light_highlights(Operator):
    bl_idname = "htt_toolbox.remove_selected_light_highlights"
    bl_label = "关闭所选灯光高光（修改灯光）"
    bl_description = "选择灯光，关闭 Eevee 高光系数和 Cycles 光泽射线可见性。保留漫反射和阴影，可单独恢复"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type == 'LIGHT' for o in context.selected_objects)

    def execute(self, context):
        return _batch(self, context, 'LIGHT', _remove_light, "已关闭 {} 盏灯的高光贡献")


class HTT_OT_restore_selected_light_highlights(Operator):
    bl_idname = "htt_toolbox.restore_selected_light_highlights"
    bl_label = "恢复灯光高光（修改灯光）"
    bl_description = "只恢复所选灯光的高光设置。原来共享灯光数据的对象会重新使用原数据，不合并临时副本修改"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(_LIGHT in o for o in context.selected_objects)

    def execute(self, context):
        return _batch(self, context, 'LIGHT', _restore_light, "已恢复 {} 盏灯的高光设置", _LIGHT)


def _has_include(collection):
    return any(item.light_linking.link_state == 'INCLUDE'
               for entries in (collection.collection_objects, collection.collection_children)
               for item in entries)


class HTT_OT_exclude_light_receivers(Operator):
    bl_idname = "htt_toolbox.exclude_light_receivers"
    bl_label = "排除所选物体（灯光链接）"
    bl_description = "选一盏灯和目标物体，排除这盏灯对目标的直接照明，包括漫反射和高光。可恢复原链接"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        engine = context.scene.render.engine
        if engine != 'CYCLES' and (bpy.app.version < (4, 5, 0) or engine not in {'BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE'}):
            self.report({'WARNING'}, "请切换到 Cycles 或 Blender 4.5 及以上的 Eevee")
            return {'CANCELLED'}
        lamps = [o for o in context.selected_objects if o.type == 'LIGHT']
        if len(lamps) != 1:
            self.report({'WARNING'}, "请只选一盏灯，再选需要排除的物体")
            return {'CANCELLED'}
        emitter = lamps[0]
        receivers = [o for o in context.selected_objects if o.type in {
            'MESH', 'CURVE', 'CURVES', 'FONT', 'SURFACE', 'META', 'VOLUME', 'POINTCLOUD'}]
        if not receivers:
            self.report({'WARNING'}, "需要同时选中网格等受光物体，不能只选灯、骨架或相机")
            return {'CANCELLED'}
        if not emitter.is_editable or _LINK in emitter:
            self.report({'WARNING'}, "灯光只读或已处理，请先恢复该灯光的链接再操作")
            return {'CANCELLED'}
        original = emitter.light_linking.receiver_collection
        working = original.copy() if original else bpy.data.collections.new("HTT_灯光排除")
        try:
            working.name = emitter.name + "_HTT_灯光排除"
            # Link only real targets, without using the global active/selected operator context.
            for receiver in receivers:
                if working.objects.get(receiver.name) != receiver:
                    working.objects.link(receiver)
            entries = dict(zip(working.objects, working.collection_objects))
            for receiver in receivers:
                entries[receiver].light_linking.link_state = 'EXCLUDE'
            if original and _has_include(original) and not _has_include(working):
                raise ValueError("排除最后一个包含项会使其他物体受照，请保留至少一个包含项")
            if any(entries[o].light_linking.link_state != 'EXCLUDE' for o in receivers):
                raise ValueError("无法写入全部排除项")
            record = {"working": working}
            if original:
                record["original"] = original
            emitter[_LINK] = record
            emitter.light_linking.receiver_collection = working
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if _LINK in emitter:
                del emitter[_LINK]
            if not working.users:
                bpy.data.collections.remove(working)
            self.report({'WARNING'}, f"未修改灯光链接。{exc}")
            return {'CANCELLED'}
        context.view_layer.objects.active = emitter
        self.report({'INFO'}, f"灯光“{emitter.name}”已排除 {len(receivers)} 个物体")
        return {'FINISHED'}


class HTT_OT_restore_light_receivers(Operator):
    bl_idname = "htt_toolbox.restore_light_receivers"
    bl_label = "恢复所选灯光（灯光链接）"
    bl_description = "恢复所选灯光原有的接收集合。其他灯光不变，临时集合上的修改不会合并到原集合"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(_LINK in o for o in context.selected_objects)

    def execute(self, context):
        return _batch(self, context, 'LIGHT', _restore_link, "已恢复 {} 盏灯的灯光链接", _LINK)


def _select_only(context, objects):
    for obj in context.selected_objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    context.view_layer.objects.active = objects[0]


class HTT_OT_select_processed_walls(Operator):
    bl_idname = "htt_toolbox.select_processed_walls"
    bl_label = "选中已处理墙面"
    bl_description = "无需预选，选中当前视图内仍有去高光记录的可选网格，方便恢复物体高光。无匹配时保留原选择"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        walls = [o for o in context.selectable_objects if o.type == 'MESH' and _WALL in o]
        if not walls:
            self.report({'INFO'}, "当前视图没有可选的已处理网格，请检查是否隐藏或锁定")
            return {'CANCELLED'}
        _select_only(context, walls)
        self.report({'INFO'}, f"已选中 {len(walls)} 个有高光恢复记录的网格")
        return {'FINISHED'}


class HTT_OT_select_processed_lights(Operator):
    bl_idname = "htt_toolbox.select_processed_lights"
    bl_label = "选中已处理灯光"
    bl_description = "仅选中当前视图中被工具箱关闭高光或排除照明的可选灯光，方便检查和恢复。无匹配时保留原选择"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        lights = [o for o in context.selectable_objects if o.type == 'LIGHT' and (_LIGHT in o or _LINK in o)]
        if not lights:
            self.report({'INFO'}, "当前视图没有可选的已处理灯光，请检查是否隐藏")
            return {'CANCELLED'}
        _select_only(context, lights)
        self.report({'INFO'}, f"已选 {len(lights)} 盏灯，高光记录 {sum(_LIGHT in o for o in lights)}，链接记录 {sum(_LINK in o for o in lights)}")
        return {'FINISHED'}


classes = (
    HTT_OT_remove_selected_highlights,
    HTT_OT_restore_selected_highlights,
    HTT_OT_remove_selected_light_highlights,
    HTT_OT_restore_selected_light_highlights,
    HTT_OT_exclude_light_receivers,
    HTT_OT_restore_light_receivers,
    HTT_OT_select_processed_lights,
    HTT_OT_select_processed_walls,
)

"""Solo scene lights in the current view layer. Never change render visibility."""
import bpy
from bpy.types import Operator

_KEY = "_htt_light_preview_v1"


def _members(layer, state):
    # Stored object references survive rename, undo and save/reopen. Ignore
    # removed objects even when a new lamp has taken the same name.
    in_layer = set(layer.objects)
    return [obj for obj in state['lamps'].values()
            if obj in in_layer and obj.type == 'LIGHT']


def _show(operator, context, step=0):
    from . import _natural_filename_key
    layer = context.view_layer
    state = layer.get(_KEY)
    if state is None:
        lamps = [o for o in context.visible_objects if o.type == 'LIGHT']
    else:
        lamps = _members(layer, state)
    if not lamps:
        operator.report({'WARNING'}, "预览灯光已移除，请恢复显示后重试" if state is not None else "当前视图没有可见灯光")
        return {'CANCELLED'}

    lamps.sort(key=lambda o: _natural_filename_key(o.name))
    selected = [o for o in lamps if o.select_get(view_layer=layer)]
    active = layer.objects.active
    if step:
        current = state.get('focus') if state is not None else None
        if current in lamps:
            target = lamps[(lamps.index(current) + step) % len(lamps)]
        elif active in selected:
            target = active
        elif selected:
            target = selected[0]
        else:
            target = lamps[0 if step > 0 else -1]
        targets = [target]
    else:
        if not selected:
            operator.report({'WARNING'}, "请先选择可见灯光" if state is None else "请选预览中的灯，或先恢复显示")
            return {'CANCELLED'}
        targets = selected
        target = active if active in selected else selected[0]

    # Keep one snapshot for repeated solo/step operations. Originally hidden
    # lights and lamps added after the first operation are outside this set.
    if state is None:
        layer[_KEY] = {'lamps': {str(i): o for i, o in enumerate(lamps)}}
        state = layer[_KEY]
    state['focus'] = target
    state['count'] = len(targets)
    state['position'] = lamps.index(target) + 1
    state['total'] = len(lamps)
    target_set = set(targets)
    for obj in lamps:
        hidden = obj not in target_set
        if obj.hide_get(view_layer=layer) != hidden:
            obj.hide_set(hidden, view_layer=layer)
    layer.update()

    # Never unlock a lamp in the outliner. Only replace selection if there
    # is a selectable target. Keep the located light selected after restore.
    selectable = set(context.selectable_objects)
    choices = [o for o in targets if o in selectable]
    if choices:
        for obj in context.selected_objects:
            if obj not in target_set:
                obj.select_set(False)
        for obj in choices:
            obj.select_set(True)
        layer.objects.active = target if target in choices else choices[0]
    if len(targets) == 1:
        message = f"预览 {state['position']}/{len(lamps)} · {target.name}"
    else:
        message = f"预览所选 {len(targets)} 盏灯"
    if not choices:
        message += "（灯光不可选或已被集合隐藏）"
    operator.report({'INFO'}, message)
    return {'FINISHED'}


class HTT_OT_solo_lights(Operator):
    bl_idname = 'htt_toolbox.solo_lights'
    bl_label = "只看选中灯"
    bl_description = "选一盏或多盏灯，只在当前视图层隐藏其他可见灯。用渲染预览对比，检查后点恢复显示。不改变正式渲染"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.type == 'LIGHT' for o in context.selected_objects)

    def execute(self, context):
        return _show(self, context)


class HTT_OT_previous_light(Operator):
    bl_idname = 'htt_toolbox.previous_light'
    bl_label = "上一盏"
    bl_description = "在当前视图层按名称数字顺序倒序逐盏预览。可从选中灯开始，不改正式渲染。结束后点恢复显示"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        return _show(self, context, -1)


class HTT_OT_next_light(Operator):
    bl_idname = 'htt_toolbox.next_light'
    bl_label = "下一盏"
    bl_description = "在当前视图层按名称数字顺序逐盏预览。可从选中灯开始，不改正式渲染。结束后点恢复显示"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        return _show(self, context, 1)


class HTT_OT_restore_light_preview(Operator):
    bl_idname = 'htt_toolbox.restore_light_preview'
    bl_label = "恢复显示"
    bl_description = "无需选择，恢复本视图层预览前可见的灯，保留当前选择。不改变高光设置、灯光链接或渲染开关"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _KEY in context.view_layer

    def execute(self, context):
        layer = context.view_layer
        for obj in _members(layer, layer[_KEY]):
            if obj.hide_get(view_layer=layer):
                obj.hide_set(False, view_layer=layer)
        del layer[_KEY]
        layer.update()
        self.report({'INFO'}, "已恢复本视图层的灯光显示")
        return {'FINISHED'}


def draw(layout, context):
    box = layout.box()
    state = context.view_layer.get(_KEY)
    if state is None:
        box.label(text="逐灯排查 · 建议使用渲染预览", icon='LIGHT')
    else:
        focus = state.get('focus')
        if state.get('count', 0) > 1:
            title = f"正在预览所选 {state['count']} 盏灯"
        elif focus:
            title = f"{state['position']}/{state['total']}  {focus.name}"
        else:
            title = "灯光已移除，可继续切换或恢复"
        box.label(text=title, icon='LIGHT')
    row = box.row(align=True)
    row.operator('htt_toolbox.solo_lights', icon='HIDE_OFF')
    row.operator('htt_toolbox.restore_light_preview', icon='LOOP_BACK')
    row = box.row(align=True)
    row.operator('htt_toolbox.previous_light', icon='TRIA_LEFT')
    row.operator('htt_toolbox.next_light', icon='TRIA_RIGHT')
    if state is not None:
        box.label(text="仅影响视图，不改变正式渲染", icon='INFO')


classes = (HTT_OT_solo_lights, HTT_OT_previous_light, HTT_OT_next_light, HTT_OT_restore_light_preview)

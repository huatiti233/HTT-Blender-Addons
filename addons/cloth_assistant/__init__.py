bl_info = {
    "name": "布料助手 (Cloth Assistant)",
    "author": "huatiti",
    "version": (3, 6, 0),
    "blender": (4, 2, 0),
    "location": "3D 视图 > 侧栏 > 布料",
    "description": "布料预设、固定权重、单向分层碰撞与烘焙、穿模诊断及 MMD 物理检查",
    "category": "Physics",
}

import bpy
import bmesh
import hashlib
import json
import math
import os
import struct
import tempfile
import textwrap
import uuid
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup
from mathutils import Vector
from mathutils.kdtree import KDTree
from mathutils.bvhtree import BVHTree

_LAYER_GUIDE = "请到专业 → 09"


LAYER_KEY = "cloth_assistant_layer"
ROLE_KEY = "cloth_assistant_role"
LAYER_AUTO_COLLISION_KEY = "cloth_assistant_auto_layer_collision"
LAYER_COLLISION_PREV_USE_KEY = "cloth_assistant_layer_collision_prev_use"
WIND_KEY = "cloth_assistant_test_wind"
WIND_SOURCE_KEY = "cloth_assistant_wind_source"
PROXY_KEY = "cloth_assistant_collision_proxy"
PROXY_SOURCE_KEY = "cloth_assistant_proxy_source"
PROXY_SOURCE_ID_KEY = "cloth_assistant_proxy_source_id"
PROXY_FOLLOW_KEY = "cloth_assistant_proxy_follows_source"
DECORATION_GROUP = "CA_Decoration_Candidates"
DECORATION_COLOR = "Cloth_Decoration_Candidates"
SCALE_REFERENCE_KEY = "cloth_assistant_scale_reference"
SCALE_FACTOR_KEY = "cloth_assistant_absolute_scale_factor"
SCALE_MEASURE_VERSION_KEY = "cloth_assistant_scale_measure_version"
SCALE_MEASURE_VERSION = 3
LAYER_NAMES = {
    'BODY': (0, "身体碰撞体", False),
    'INNER': (1, "内层衣服", True),
    'MIDDLE': (2, "中层衣服", True),
    'OUTER': (3, "外层衣服", True),
    'SLEEVE': (4, "大袖/附件", True),
}


def _confirm_change(self, context, event, title, message):
    return context.window_manager.invoke_confirm(self, event, title=title, message=message)


def _cloth_locked(obj):
    cloth = _find_cloth(obj) if obj else None
    if not cloth:
        return False
    cache = cloth.point_cache
    return cache.is_baked or cache.is_baking or cache.use_external


def _can_edit_cloth(operator, obj):
    if obj is None or not obj.is_editable:
        operator.report({'ERROR'}, "请选择可编辑的本地衣服")
        return False
    if _cloth_locked(obj):
        operator.report({'ERROR'}, f"{obj.name} 正在烘焙、已烘焙或使用外部缓存。请先停止烘焙、清除烘焙或断开外部缓存")
        return False
    return True


def _display_length(scene, value):
    unit = scene.unit_settings
    scaled = value * unit.scale_length
    suffix = " m"
    if unit.system == 'METRIC':
        if abs(scaled) < 0.01:
            return f"{scaled * 1000:.4g} mm"
        if abs(scaled) < 1.0:
            return f"{scaled * 100:.4g} cm"
    return f"{scaled:.5g}{suffix}"


def _source_vertices_and_edges(obj, respect_selection=True, ignore_decorations=False):
    """Return indices to measure; edit-mode selection is respected when usable."""
    mesh = obj.data
    if respect_selection and obj.mode == 'EDIT':
        bm = bmesh.from_edit_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.verts.index_update()
        chosen = {v.index for v in bm.verts if v.select and not v.hide}
        if len(chosen) >= 2:
            coords = {v.index: obj.matrix_world @ v.co for v in bm.verts if v.index in chosen}
            edges = [(e.verts[0].index, e.verts[1].index) for e in bm.edges
                     if e.verts[0].index in chosen and e.verts[1].index in chosen]
            return coords, edges, True
        # Object-mode arrays can still contain the mesh from before entering Edit Mode.
        coords = {v.index: obj.matrix_world @ v.co for v in bm.verts if not v.hide}
        edges = [(e.verts[0].index, e.verts[1].index) for e in bm.edges if not e.hide
                 and e.verts[0].index in coords and e.verts[1].index in coords]
        return coords, edges, False
    ignored = set()
    if ignore_decorations and obj.get('_ca_decoration_scan'):
        group = obj.vertex_groups.get(DECORATION_GROUP)
        if group is not None:
            _group, weights = _vertex_group_weights(obj, DECORATION_GROUP)
            ignored = {index for index, weight in enumerate(weights) if weight > 0.5}
    coords = {v.index: obj.matrix_world @ v.co for v in mesh.vertices if v.index not in ignored}
    edges = [(e.vertices[0], e.vertices[1]) for e in mesh.edges
             if e.vertices[0] not in ignored and e.vertices[1] not in ignored]
    return coords, edges, False


def _percentile(sorted_values, fraction):
    """Return a linearly interpolated percentile from sorted values."""
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    blend = position - lower
    return sorted_values[lower] * (1.0 - blend) + sorted_values[upper] * blend


def _edge_statistics(coords, edges):
    lengths = sorted(
        (coords[a] - coords[b]).length
        for a, b in edges
        if a in coords and b in coords and (coords[a] - coords[b]).length > 1e-12
    )
    if not lengths:
        return 0.0, 0.0, 0.0, 0
    return lengths[0], _percentile(lengths, 0.10), _percentile(lengths, 0.50), len(lengths)


def _measure(obj, respect_selection=True, ignore_decorations=False):
    coords, edges, selection_only = _source_vertices_and_edges(
        obj, respect_selection, ignore_decorations)
    if len(coords) < 2:
        raise ValueError("至少需要两个顶点")

    tree = KDTree(len(coords))
    for index, co in coords.items():
        tree.insert(co, index)
    tree.balance()

    nearest = float('inf')
    for index, co in coords.items():
        for _co, other, distance in tree.find_n(co, min(2, len(coords))):
            if other != index:
                nearest = min(nearest, distance)

    edge_min, edge_p10, edge_median, edge_count = _edge_statistics(coords, edges)
    return nearest, edge_min, edge_p10, edge_median, edge_count, len(coords), selection_only


def _find_cloth(obj):
    return next((modifier for modifier in obj.modifiers if modifier.type == 'CLOTH'), None)


def _analysis_signature(obj, ignore_decorations=False):
    """Small deterministic fingerprint for topology, coordinates and transform."""
    coords, edges, selection_only = _source_vertices_and_edges(
        obj, ignore_decorations=ignore_decorations)
    digest = hashlib.blake2b(digest_size=16)
    digest.update(struct.pack("<II??", len(coords), len(edges), selection_only, ignore_decorations))
    for index, co in coords.items():
        digest.update(struct.pack("<I3f", index, *co))
    for a, b in edges:
        digest.update(struct.pack("<II", a, b))
    return digest.hexdigest()


def _draw_report(layout, report_text, show_passes=False, width=34):
    friendly_prefixes = {
        "[严重]": "[必须处理]",
        "[警告]": "[建议处理]",
        "[处理]": "[怎么做]",
        "[通过]": "[正常]",
        "[可能原因]": "[可能是]",
        "[已修改]": "[已经帮你调整]",
        "[下一步]": "[接下来]",
    }
    for original in report_text.splitlines():
        if not show_passes and original.startswith("[通过]"):
            continue
        icon = ('ERROR' if original.startswith("[严重]") else
                'CHECKMARK' if original.startswith("[通过]") else 'INFO')
        display = original
        for prefix, replacement in friendly_prefixes.items():
            if original.startswith(prefix):
                display = replacement + original[len(prefix):]
                break
        chunks = textwrap.wrap(display, width=width, break_long_words=True,
                               break_on_hyphens=False) or [""]
        for index, chunk in enumerate(chunks):
            layout.label(text=chunk, icon=icon if index == 0 else 'BLANK1')


def _paired_issue_report(errors, warnings, passes, resolver):
    """Place an actionable fix directly after every reported issue."""
    lines = []
    for severity, issues in (("严重", errors), ("警告", warnings)):
        for issue in issues:
            lines.append(f"[{severity}] {issue}")
            action = resolver(issue)
            lines.append(f"[处理] {action or '请根据当前对象用途确认后修正，并重新运行检查'}")
    lines.extend("[通过] " + item for item in passes)
    return "\n".join(lines) if lines else "未发现可报告项目"


def _draw_cloth_preset(layout, context, professional=False):
    props = context.scene.cloth_distance_advisor
    box = layout.box()
    titles = {
        'WEARABLE': "服装预设", 'FREE_OBJECT': "自由物体预设",
        'HAIR_RIBBON': "毛发/飘带预设", 'NATURAL_SHEET': "自然薄片预设",
    }
    fields = {
        'WEARABLE': "wearable_preset", 'FREE_OBJECT': "free_object_preset",
        'HAIR_RIBBON': "hair_ribbon_preset", 'NATURAL_SHEET': "natural_sheet_preset",
    }
    box.label(text=titles[props.simulation_purpose], icon='PRESET')
    box.prop(props, fields[props.simulation_purpose], text="类型")
    if props.cloth_preset == 'USER':
        box.prop(props, "user_preset_selected", text="我的预设")

    if professional:
        material = box.column(align=True)
        row = material.row(align=True)
        row.prop(props, "preset_mass")
        row.prop(props, "preset_air_damping")
        row = material.row(align=True)
        row.prop(props, "preset_tension")
        row.prop(props, "preset_compression")
        row = material.row(align=True)
        row.prop(props, "preset_shear")
        row.prop(props, "preset_bending")
        row = material.row(align=True)
        row.prop(props, "preset_spring_damping")
        row.prop(props, "preset_bending_damping")
        material.prop(props, "preset_self_friction")
        row = material.row(align=True)
        row.prop(props, "cloth_quality")
        row.prop(props, "cloth_collision_quality")
        material.prop(props, "cloth_speed")
    else:
        row = box.row(align=True)
        row.prop(props, "preset_bending", text="柔软/硬挺")
        row.prop(props, "preset_air_damping", text="空气阻尼")
        row = box.row(align=True)
        row.prop(props, "preset_self_friction", text="自摩擦")
        row.prop(props, "cloth_quality", text="质量")

    row = box.row(align=True)
    row.operator("cloth_distance.apply_cloth_preset", icon='CHECKMARK')
    row.operator("cloth_distance.view_cloth_preset", text="查看参数", icon='INFO')
    tools = box.row()
    tools.prop(
        props, "show_user_preset_tools", text="个人预设管理", emboss=False,
        icon='DISCLOSURE_TRI_DOWN' if props.show_user_preset_tools else 'DISCLOSURE_TRI_RIGHT')
    if props.show_user_preset_tools:
        box.operator("cloth_distance.read_cloth_preset", icon='IMPORT')
        box.prop(props, "user_preset_name")
        box.operator("cloth_distance.save_user_preset", icon='ADD')
        box.prop(props, "user_preset_selected", text="已保存")
        box.operator("cloth_distance.delete_user_preset", icon='TRASH')
        box.label(text="个人预设保存在 Blender 配置目录", icon='INFO')
    if props.motion_mode == 'FREE':
        box.label(text="套用预设会解除固定组绑定", icon='ERROR')


def _draw_simulation_setup(layout, context, compact=False):
    props = context.scene.cloth_distance_advisor
    box = layout.box()
    box.label(text="模拟设置", icon='MOD_CLOTH')
    box.prop(props, "simulation_purpose", text="用途")
    row = box.row(align=True)
    row.prop(props, "motion_mode", text="运动")
    row.prop(props, "collision_environment", text="碰撞")
    if not compact:
        examples = {
            'WEARABLE': "衣服、裙子、披风；通常固定并与人物碰撞",
            'FREE_OBJECT': "落布、旗帜、窗帘、晾晒衣物",
            'HAIR_RIBBON': "发片、飘带、流苏；通常固定根部",
            'NATURAL_SHEET': "叶片、花瓣、纸片；大量对象不建议逐个 Cloth",
        }
        box.label(text=examples[props.simulation_purpose], icon='INFO')
        if props.motion_mode == 'FREE':
            box.label(text="完全自由：无需固定顶点组", icon='CHECKMARK')
        if props.collision_environment == 'NONE':
            box.label(text="无碰撞体：应用布料时会关闭物体碰撞", icon='CHECKMARK')


def _analysis_is_current(props, obj):
    # Panel redraws must not walk the entire mesh. Apply checks the full signature.
    if obj is None or props.analysis_source != obj or props.measured_count < 2:
        return False
    return bool(props.analysis_signature) and (not props.used_selection or obj.mode == 'EDIT')


def _professional_ui(context):
    props = getattr(context.scene, "cloth_distance_advisor", None)
    return props is not None and props.ui_mode == 'PRO'


def _fast_ui(context):
    props = getattr(context.scene, "cloth_distance_advisor", None)
    return props is not None and props.ui_mode == 'FAST'


def _detect_ui(context):
    props = getattr(context.scene, "cloth_distance_advisor", None)
    return props is not None and props.ui_mode == 'DETECT'


def _update_ui_mode(self, context):
    if context.screen:
        for area in context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


QUALITY_PRESETS = {
    'PREVIEW': (6, 4, 1.0),
    'NORMAL': (10, 6, 1.0),
    'STABLE': (14, 8, 0.9),
    'FINAL': (20, 10, 1.0),
}

MMD_RIGID_QUALITY_PRESETS = {
    'PREVIEW': (4, 8, 1.0),
    'MMD_DEFAULT': (6, 10, 1.0),
    'STABLE': (10, 20, 1.0),
    'HIGH': (15, 30, 1.0),
}


CLOTH_PRESETS = {
    'SILK': dict(mass=0.20, air=1.0, tension=12.0, compression=12.0, shear=4.0, bending=0.20,
                 spring_damping=4.0, bending_damping=0.30, self_friction=2.0,
                 quality=12, collision_quality=7, speed=1.0, self_factor=0.15, object_factor=0.07),
    'LIGHT_TOP': dict(mass=0.22, air=1.1, tension=18.0, compression=18.0, shear=6.0, bending=0.35,
                      spring_damping=5.0, bending_damping=0.50, self_friction=2.0,
                      quality=12, collision_quality=7, speed=1.0, self_factor=0.14, object_factor=0.07),
    'CASUAL_JACKET': dict(mass=0.50, air=1.4, tension=28.0, compression=28.0, shear=10.0, bending=1.80,
                          spring_damping=8.0, bending_damping=1.60, self_friction=3.0,
                          quality=14, collision_quality=8, speed=1.0, self_factor=0.15, object_factor=0.07),
    'KNIT_TOP': dict(mass=0.42, air=1.5, tension=20.0, compression=18.0, shear=7.0, bending=1.10,
                     spring_damping=8.0, bending_damping=1.40, self_friction=4.0,
                     quality=12, collision_quality=7, speed=0.95, self_factor=0.15, object_factor=0.07),
    'STRUCTURED_JACKET': dict(mass=0.65, air=1.3, tension=45.0, compression=45.0, shear=16.0, bending=3.50,
                              spring_damping=10.0, bending_damping=2.80, self_friction=4.0,
                              quality=14, collision_quality=8, speed=1.0, self_factor=0.15, object_factor=0.07),
    'SHORT_SKIRT': dict(mass=0.25, air=1.0, tension=16.0, compression=16.0, shear=5.0, bending=0.45,
                        spring_damping=5.0, bending_damping=0.50, self_friction=3.0,
                        quality=10, collision_quality=6, speed=1.0, self_factor=0.17, object_factor=0.08),
    'KNEE_SKIRT': dict(mass=0.34, air=1.2, tension=18.0, compression=18.0, shear=6.0, bending=0.70,
                       spring_damping=6.0, bending_damping=0.80, self_friction=3.0,
                       quality=12, collision_quality=7, speed=1.0, self_factor=0.16, object_factor=0.08),
    'PLEATED_SKIRT': dict(mass=0.32, air=1.3, tension=20.0, compression=18.0, shear=6.0, bending=0.45,
                          spring_damping=7.0, bending_damping=0.80, self_friction=2.0,
                          quality=14, collision_quality=8, speed=0.95, self_factor=0.15, object_factor=0.07),
    'FULL_SKIRT': dict(mass=0.40, air=1.6, tension=20.0, compression=20.0, shear=7.0, bending=0.65,
                       spring_damping=7.0, bending_damping=1.00, self_friction=2.5,
                       quality=14, collision_quality=9, speed=0.95, self_factor=0.15, object_factor=0.07),
    'SKIRT': dict(mass=0.30, air=1.0, tension=15.0, compression=15.0, shear=5.0, bending=0.50,
                  spring_damping=5.0, bending_damping=0.50, self_friction=4.0,
                  quality=10, collision_quality=6, speed=1.0, self_factor=0.18, object_factor=0.08),
    'LONG_SKIRT': dict(mass=0.40, air=1.5, tension=18.0, compression=18.0, shear=6.0, bending=0.80,
                       spring_damping=6.0, bending_damping=1.00, self_friction=3.0,
                       quality=14, collision_quality=8, speed=0.95, self_factor=0.15, object_factor=0.07),
    'HEAVY_SKIRT': dict(mass=0.70, air=2.0, tension=30.0, compression=30.0, shear=10.0, bending=2.50,
                        spring_damping=8.0, bending_damping=2.00, self_friction=4.0,
                        quality=14, collision_quality=8, speed=0.95, self_factor=0.15, object_factor=0.07),
    'DRESS': dict(mass=0.35, air=1.2, tension=18.0, compression=18.0, shear=6.0, bending=0.70,
                  spring_damping=6.0, bending_damping=0.80, self_friction=3.0,
                  quality=12, collision_quality=7, speed=1.0, self_factor=0.16, object_factor=0.08),
    'HANFU_OUTER': dict(mass=0.45, air=1.5, tension=22.0, compression=22.0, shear=7.0, bending=1.00,
                        spring_damping=7.0, bending_damping=1.20, self_friction=3.0,
                        quality=14, collision_quality=8, speed=0.95, self_factor=0.15, object_factor=0.07),
    'WIDE_SLEEVE': dict(mass=0.25, air=1.5, tension=14.0, compression=14.0, shear=4.0, bending=0.35,
                        spring_damping=6.0, bending_damping=0.60, self_friction=2.0,
                        quality=14, collision_quality=8, speed=0.90, self_factor=0.14, object_factor=0.07),
    'CAPE': dict(mass=0.45, air=1.5, tension=20.0, compression=20.0, shear=7.0, bending=1.20,
                 spring_damping=7.0, bending_damping=1.20, self_friction=3.0,
                 quality=14, collision_quality=8, speed=0.95, self_factor=0.15, object_factor=0.07),
    'RIBBON': dict(mass=0.15, air=1.8, tension=10.0, compression=10.0, shear=3.0, bending=0.15,
                   spring_damping=5.0, bending_damping=0.35, self_friction=1.0,
                   quality=12, collision_quality=7, speed=0.90, self_factor=0.12, object_factor=0.06),
    'HAIR': dict(mass=0.12, air=2.0, tension=12.0, compression=12.0, shear=4.0, bending=0.30,
                 spring_damping=7.0, bending_damping=0.80, self_friction=2.0,
                 quality=14, collision_quality=8, speed=0.90, self_factor=0.12, object_factor=0.06),
    'ELASTIC': dict(mass=0.30, air=1.0, tension=40.0, compression=30.0, shear=15.0, bending=1.00,
                    spring_damping=8.0, bending_damping=1.00, self_friction=4.0,
                    quality=12, collision_quality=7, speed=1.0, self_factor=0.14, object_factor=0.07),
    'COAT': dict(mass=0.80, air=2.0, tension=40.0, compression=40.0, shear=15.0, bending=4.00,
                 spring_damping=10.0, bending_damping=3.00, self_friction=4.0,
                 quality=14, collision_quality=8, speed=1.0, self_factor=0.16, object_factor=0.08),
    'LAYER_INNER': dict(mass=0.25, air=1.0, tension=20.0, compression=20.0, shear=7.0, bending=0.60,
                        spring_damping=7.0, bending_damping=0.80, self_friction=1.0,
                        quality=14, collision_quality=8, speed=1.0, self_factor=0.12, object_factor=0.06),
    'LAYER_OUTER': dict(mass=0.45, air=1.5, tension=24.0, compression=24.0, shear=8.0, bending=1.20,
                        spring_damping=8.0, bending_damping=1.40, self_friction=2.0,
                        quality=16, collision_quality=9, speed=0.95, self_factor=0.15, object_factor=0.07),
    'FREE_LIGHT': dict(mass=0.18, air=1.2, tension=12.0, compression=12.0, shear=4.0, bending=0.18,
                       spring_damping=4.0, bending_damping=0.35, self_friction=2.0,
                       quality=12, collision_quality=7, speed=1.0, self_factor=0.15, object_factor=0.07),
    'FREE_COTTON': dict(mass=0.35, air=1.0, tension=18.0, compression=18.0, shear=6.0, bending=0.70,
                        spring_damping=6.0, bending_damping=0.80, self_friction=3.0,
                        quality=12, collision_quality=7, speed=1.0, self_factor=0.16, object_factor=0.08),
    'FREE_HEAVY': dict(mass=0.75, air=1.5, tension=32.0, compression=32.0, shear=12.0, bending=3.00,
                       spring_damping=9.0, bending_damping=2.50, self_friction=4.0,
                       quality=14, collision_quality=8, speed=1.0, self_factor=0.16, object_factor=0.08),
    'FLAG': dict(mass=0.22, air=1.8, tension=20.0, compression=18.0, shear=6.0, bending=0.30,
                 spring_damping=5.0, bending_damping=0.50, self_friction=1.0,
                 quality=14, collision_quality=6, speed=1.0, self_factor=0.12, object_factor=0.06),
    'CURTAIN': dict(mass=0.50, air=1.3, tension=24.0, compression=24.0, shear=8.0, bending=1.50,
                    spring_damping=7.0, bending_damping=1.40, self_friction=3.0,
                    quality=12, collision_quality=7, speed=1.0, self_factor=0.15, object_factor=0.07),
    'SHORT_HAIR': dict(mass=0.18, air=2.2, tension=20.0, compression=20.0, shear=7.0, bending=0.80,
                       spring_damping=8.0, bending_damping=1.20, self_friction=2.0,
                       quality=14, collision_quality=8, speed=0.95, self_factor=0.12, object_factor=0.06),
    'TASSEL': dict(mass=0.12, air=2.0, tension=10.0, compression=10.0, shear=3.0, bending=0.12,
                   spring_damping=6.0, bending_damping=0.45, self_friction=1.0,
                   quality=14, collision_quality=7, speed=0.90, self_factor=0.12, object_factor=0.06),
    'LEAF': dict(mass=0.08, air=2.5, tension=35.0, compression=35.0, shear=12.0, bending=1.20,
                 spring_damping=8.0, bending_damping=1.50, self_friction=1.0,
                 quality=10, collision_quality=5, speed=1.0, self_factor=0.10, object_factor=0.05),
    'PETAL': dict(mass=0.04, air=3.0, tension=18.0, compression=18.0, shear=6.0, bending=0.18,
                  spring_damping=6.0, bending_damping=0.60, self_friction=1.0,
                  quality=10, collision_quality=5, speed=0.95, self_factor=0.10, object_factor=0.05),
    'PAPER': dict(mass=0.10, air=2.2, tension=50.0, compression=50.0, shear=18.0, bending=4.00,
                  spring_damping=8.0, bending_damping=2.00, self_friction=2.0,
                  quality=10, collision_quality=5, speed=1.0, self_factor=0.10, object_factor=0.05),
}

CLOTH_PRESET_NAMES = {
    'SILK': "轻薄丝绸", 'LIGHT_TOP': "轻薄上衣/衬衫", 'CASUAL_JACKET': "普通外套",
    'KNIT_TOP': "卫衣/针织衫", 'STRUCTURED_JACKET': "西装/硬挺外套",
    'SHORT_SKIRT': "短裙", 'KNEE_SKIRT': "及膝裙", 'PLEATED_SKIRT': "百褶裙",
    'FULL_SKIRT': "大摆裙/伞裙", 'SKIRT': "普通裙装", 'LONG_SKIRT': "长裙",
    'HEAVY_SKIRT': "厚重长裙", 'DRESS': "连衣裙", 'HANFU_OUTER': "古风长外衣",
    'WIDE_SLEEVE': "古风大袖", 'CAPE': "披风/斗篷", 'RIBBON': "飘带/围巾",
    'HAIR': "长发/发片", 'ELASTIC': "贴身弹性衣物", 'COAT': "厚重外套",
    'LAYER_INNER': "多层衣服·内层", 'LAYER_OUTER': "多层衣服·外层",
    'FREE_LIGHT': "轻薄布", 'FREE_COTTON': "普通棉布", 'FREE_HEAVY': "厚布",
    'FLAG': "旗帜", 'CURTAIN': "窗帘/晾晒衣物", 'SHORT_HAIR': "短发片",
    'TASSEL': "流苏", 'LEAF': "树叶", 'PETAL': "花瓣", 'PAPER': "纸片",
    'CUSTOM': "当前自定义", 'USER': "我的预设",
}


def _user_preset_path():
    return bpy.utils.user_resource('CONFIG', path="cloth_assistant_user_presets.json")


def _load_user_presets(*, strict=False):
    path = _user_preset_path()
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or any(
                not name.strip() or name == '_NONE' or not isinstance(values, dict) or not values
                or any(type(v) not in (int, float) or not math.isfinite(v)
                       or (k in ('quality', 'collision_quality') and not isinstance(v, int))
                       for k, v in values.items())
                for name, values in data.items()):
            raise ValueError("预设文件格式异常")
        return data
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        if strict:
            raise ValueError(f"无法读取原预设，已保留原文件：{exc}") from exc
        return {}


def _save_user_presets(data):
    path = _user_preset_path()
    if not path:
        raise OSError("无法取得 Blender 配置目录")
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, scratch = tempfile.mkstemp(dir=directory, prefix='ca_presets_', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        os.replace(scratch, path)
    finally:
        if os.path.exists(scratch):
            os.unlink(scratch)


USER_PRESET_ENUM_CACHE = []


def _user_preset_items(_self, _context):
    global USER_PRESET_ENUM_CACHE
    names = sorted(_load_user_presets(), key=str.casefold)
    USER_PRESET_ENUM_CACHE = ([(name, name, "应用个人保存的服装预设") for name in names]
                              or [('_NONE', "尚未保存预设", "请先保存一个个人预设")])
    return USER_PRESET_ENUM_CACHE


def _preset_payload_from_props(props):
    return dict(
        mass=props.preset_mass, air=props.preset_air_damping,
        tension=props.preset_tension, compression=props.preset_compression,
        shear=props.preset_shear, bending=props.preset_bending,
        spring_damping=props.preset_spring_damping, bending_damping=props.preset_bending_damping,
        self_friction=props.preset_self_friction, quality=props.cloth_quality,
        collision_quality=props.cloth_collision_quality, speed=props.cloth_speed,
        self_factor=props.self_factor, object_factor=props.object_factor)


def _payload_to_props(props, payload):
    mapping = {
        'mass': 'preset_mass', 'air': 'preset_air_damping', 'tension': 'preset_tension',
        'compression': 'preset_compression', 'shear': 'preset_shear', 'bending': 'preset_bending',
        'spring_damping': 'preset_spring_damping', 'bending_damping': 'preset_bending_damping',
        'self_friction': 'preset_self_friction', 'quality': 'cloth_quality',
        'collision_quality': 'cloth_collision_quality', 'speed': 'cloth_speed',
        'self_factor': 'self_factor', 'object_factor': 'object_factor',
    }
    for key, attribute in mapping.items():
        if key in payload:
            setattr(props, attribute, payload[key])


def _update_cloth_preset(self, _context):
    payload = CLOTH_PRESETS.get(self.cloth_preset)
    if self.cloth_preset == 'USER':
        payload = _load_user_presets().get(self.user_preset_selected)
    if isinstance(payload, dict):
        _payload_to_props(self, payload)


def _refresh_distances(props, _context=None):
    if props.measured_count < 2:
        return
    basis = props.edge_p10 if props.edge_p10 > 1e-12 else props.nearest_distance
    props.recommended_self = min(0.1, max(0.001, basis * props.self_factor))
    props.recommended_object = min(1.0, max(0.001, basis * props.object_factor))


def _sync_preset(self, context, field):
    self.cloth_preset = getattr(self, field)


def _update_wearable_preset(self, context):
    _sync_preset(self, context, "wearable_preset")


def _update_free_object_preset(self, context):
    _sync_preset(self, context, "free_object_preset")


def _update_hair_ribbon_preset(self, context):
    _sync_preset(self, context, "hair_ribbon_preset")


def _update_natural_sheet_preset(self, context):
    _sync_preset(self, context, "natural_sheet_preset")


def _update_simulation_purpose(self, context):
    defaults = {
        'WEARABLE': ("wearable_preset", 'PINNED', 'REQUIRED'),
        'FREE_OBJECT': ("free_object_preset", 'PINNED', 'NONE'),
        'HAIR_RIBBON': ("hair_ribbon_preset", 'PINNED', 'REQUIRED'),
        'NATURAL_SHEET': ("natural_sheet_preset", 'PINNED', 'NONE'),
    }
    field, motion, collision = defaults[self.simulation_purpose]
    self.motion_mode = motion
    self.collision_environment = collision
    self.cloth_preset = getattr(self, field)


def _update_user_preset(self, _context):
    payload = _load_user_presets().get(self.user_preset_selected)
    if isinstance(payload, dict):
        _payload_to_props(self, payload)


def _update_quality_preset(self, _context):
    values = QUALITY_PRESETS.get(self.quality_preset)
    if values is not None:
        self.cloth_quality, self.cloth_collision_quality, self.cloth_speed = values


def _update_mmd_rigid_quality(self, _context):
    values = MMD_RIGID_QUALITY_PRESETS.get(self.mmd_rigid_quality)
    if values is not None:
        self.mmd_substeps, self.mmd_iterations, self.mmd_time_scale = values


def _find_collision(obj):
    return next((modifier for modifier in obj.modifiers if modifier.type == 'COLLISION'), None)


def _ensure_collision(obj):
    modifier = _find_collision(obj)
    if modifier is None:
        modifier = obj.modifiers.new(name="Collision", type='COLLISION')
    obj.collision.use = True
    return modifier


_LAYER_MASK = "cloth_assistant_collision_filter"
_LAYER_MASK_OWNER = "cloth_assistant_owned_filter"
_LAYER_ORIGINAL = "cloth_assistant_original_filter"
_LAYER_MANUAL = "cloth_assistant_manual_collision"
_LAYER_MANUAL_INDEX = "cloth_assistant_manual_index"


def _layer_filter(obj):
    mask = obj.get(_LAYER_MASK)
    return mask if isinstance(mask, bpy.types.Collection) and mask.get(_LAYER_MASK_OWNER) else None


def _original_filter(obj, cloth):
    mask = _layer_filter(obj)
    current = cloth.collision_settings.collection
    return mask.get(_LAYER_ORIGINAL) if mask and current == mask else current


def _drop_layer_filter(obj):
    """Restore only a filter still in use. A user-selected replacement wins."""
    mask = _layer_filter(obj)
    if _LAYER_MASK in obj:
        del obj[_LAYER_MASK]
    if not mask:
        return
    cloth = _find_cloth(obj)
    if cloth and cloth.collision_settings.collection == mask:
        cloth.collision_settings.collection = mask.get(_LAYER_ORIGINAL)
    # Cloth's collision collection is a weak reference. Never delete a shared mask.
    if not mask.users and not any(
            mod.type == 'CLOTH' and mod.collision_settings.collection == mask
            for other in bpy.data.objects for mod in other.modifiers):
        bpy.data.collections.remove(mask)


def _apply_layer_filter(obj, targets):
    """An unlinked collection filters physics without adding objects to the view layer."""
    cloth = _find_cloth(obj)
    original = _original_filter(obj, cloth)
    mask = _layer_filter(obj)
    if mask and cloth.collision_settings.collection == mask and set(mask.all_objects) == set(targets):
        return False
    if mask:
        _drop_layer_filter(obj)
    mask = bpy.data.collections.new("CA Filter · " + obj.name)
    mask[_LAYER_MASK_OWNER] = True
    obj[_LAYER_MASK] = mask
    if original:
        mask[_LAYER_ORIGINAL] = original
    for target in targets:
        mask.objects.link(target)
    cloth.collision_settings.collection = mask
    return True


def _remove_auto_layer_collision(obj):
    """Remove only a Collision modifier created by the layered bake workflow."""
    marker = obj.get(LAYER_AUTO_COLLISION_KEY, "")
    if not marker:
        return False
    modifier = obj.modifiers.get(marker)
    # A replacement may be the only remaining collider. Never infer ownership from count.
    owned = modifier is not None and modifier.type == 'COLLISION' and marker.startswith("CA Layer Collision")
    if owned:
        obj.modifiers.remove(modifier)
    del obj[LAYER_AUTO_COLLISION_KEY]
    return owned


def _remember_manual_collision(obj, modifier):
    if LAYER_COLLISION_PREV_USE_KEY not in obj:
        obj[LAYER_COLLISION_PREV_USE_KEY] = bool(obj.collision.use)
        obj[_LAYER_MANUAL] = modifier.name
        obj[_LAYER_MANUAL_INDEX] = list(obj.modifiers).index(modifier)


def _prepare_layer_collisions(objects):
    """Compatibility for callers that explicitly prepare colliders before simulation."""
    for obj in objects:
        if int(obj.get(LAYER_KEY, -1)) <= 0:
            continue
        if obj.get(LAYER_AUTO_COLLISION_KEY, ""):
            _remove_auto_layer_collision(obj)
            continue
        collision = _find_collision(obj)
        if collision is not None:
            _remember_manual_collision(obj, collision)
            obj.collision.use = False


_RELATION_NEXT = "ca_relation_next"
_RELATION_GAP = "ca_relation_thickness"
_RELATION_FRICTION = "ca_relation_friction"
_RELATION_ORIGINAL = "ca_relation_previous_distance"
_RELATION_APPLIED = "ca_relation_applied_distance"
_RELATION_USE = "ca_relation_previous_use"


def _forget_relation(inner):
    outer = inner.get(_RELATION_NEXT)
    if outer and _RELATION_ORIGINAL in inner:
        cloth = _find_cloth(outer)
        # An artist may have refined the distance since applying the preset.
        if cloth and not _cloth_locked(outer) and outer.is_editable:
            settings = cloth.collision_settings
            if abs(settings.distance_min - inner.get(_RELATION_APPLIED, -1)) < 1e-7:
                settings.distance_min = inner[_RELATION_ORIGINAL]
                if settings.use_collision and _RELATION_USE in inner:
                    settings.use_collision = bool(inner[_RELATION_USE])
    for key in (_RELATION_NEXT, _RELATION_GAP, _RELATION_FRICTION, _RELATION_ORIGINAL,
                _RELATION_APPLIED, _RELATION_USE):
        if key in inner:
            del inner[key]


def _forget_changed_relations(scene, changed):
    for obj in _layer_objects(scene):
        if _RELATION_NEXT in obj and (obj in changed or obj.get(_RELATION_NEXT) in changed):
            _forget_relation(obj)


def _ensure_layer_collision(obj, successors=()):
    """Create a tracked temporary collider, or reuse a user's pre-existing collider."""
    modifier = _find_collision(obj)
    if modifier is None:
        modifier = obj.modifiers.new(name="CA Layer Collision " + uuid.uuid4().hex[:10], type='COLLISION')
        obj[LAYER_AUTO_COLLISION_KEY] = modifier.name
        if obj.get(_RELATION_NEXT) in successors and _RELATION_GAP in obj and _RELATION_FRICTION in obj:
            obj.collision.thickness_outer = obj[_RELATION_GAP]
            obj.collision.cloth_friction = obj[_RELATION_FRICTION]
    elif obj.get(LAYER_AUTO_COLLISION_KEY) != modifier.name:
        _remember_manual_collision(obj, modifier)
    if not obj.collision.use:
        obj.collision.use = True
    return modifier


def _restore_layer_collision(obj):
    """Remove temporary layered collision and restore an original user's enable state."""
    _drop_layer_filter(obj)
    return _restore_layer_modifier(obj)


def _restore_layer_modifier(obj):
    removed = _remove_auto_layer_collision(obj)
    if LAYER_COLLISION_PREV_USE_KEY in obj:
        modifier = _find_collision(obj)
        if modifier and obj.get(_LAYER_MANUAL, modifier.name) == modifier.name:
            obj.collision.use = bool(obj[LAYER_COLLISION_PREV_USE_KEY])
            if _LAYER_MANUAL_INDEX in obj:
                index = list(obj.modifiers).index(modifier)
                previous = min(max(int(obj[_LAYER_MANUAL_INDEX]), 0), len(obj.modifiers) - 1)
                if index != previous:
                    obj.modifiers.move(index, previous)
        del obj[LAYER_COLLISION_PREV_USE_KEY]
    for key in (_LAYER_MANUAL, _LAYER_MANUAL_INDEX):
        if key in obj:
            del obj[key]
    return removed


def _layer_objects(scene):
    objects = [obj for obj in scene.objects if obj.type == 'MESH' and LAYER_KEY in obj]
    return sorted(objects, key=lambda obj: (int(obj.get(LAYER_KEY, 99)), obj.name.casefold()))


def _object_bvh(obj):
    mesh = obj.data
    vertices = [obj.matrix_world @ vert.co for vert in mesh.vertices]
    polygons = [tuple(poly.vertices) for poly in mesh.polygons]
    if not vertices or not polygons:
        return None
    return BVHTree.FromPolygons(vertices, polygons, all_triangles=False)


def _initial_bvhs(context, objects, start):
    """Include the posed armature, shape keys and animated transforms at the solve start."""
    scene = context.scene
    previous = scene.frame_current, scene.frame_subframe
    try:
        if previous != (start, 0.0):
            scene.frame_set(start)
        depsgraph = context.evaluated_depsgraph_get()
        return {obj.name_full: _object_bvh(obj.evaluated_get(depsgraph)) for obj in objects}
    finally:
        if previous != (scene.frame_current, scene.frame_subframe):
            scene.frame_set(previous[0], subframe=previous[1])


def _vertex_group_weights(obj, group_name):
    group = obj.vertex_groups.get(group_name) if group_name else None
    weights = [0.0] * len(obj.data.vertices)
    if group is None:
        return None, weights
    group_index = group.index
    for vertex in obj.data.vertices:
        for membership in vertex.groups:
            if membership.group == group_index:
                weights[vertex.index] = membership.weight
                break
    return group, weights


def _garment_pair_changed(props, _context):
    if props.get("_ca_suggested_gap", False):
        props.garment_gap = 0.002
    props.garment_relation_report = "衣物已更换，请重新分析或手动输入间距"


def _garment_gap_changed(props, _context):
    if "_ca_suggested_gap" in props:
        del props["_ca_suggested_gap"]


def _mesh_object_poll(_self, obj):
    return obj is not None and obj.type == 'MESH'


def _object_edge_p10(obj):
    mesh = obj.data
    world = obj.matrix_world
    lengths = sorted(
        (world @ mesh.vertices[edge.vertices[0]].co - world @ mesh.vertices[edge.vertices[1]].co).length
        for edge in mesh.edges
    )
    lengths = [length for length in lengths if length > 1e-12]
    return _percentile(lengths, 0.10) if lengths else 0.0


def _scale_measure(obj):
    """Local bounding box diagonal in world units; rotation alone must not change scale."""
    if not obj.bound_box:
        return 0.0
    return (obj.matrix_world.to_3x3() @ (Vector(obj.bound_box[6]) - Vector(obj.bound_box[0]))).length


def _uniform_transform_scale(obj):
    values = [abs(value) for value in obj.scale]
    average = sum(values) / 3.0
    uniform = max(values) - min(values) <= max(0.001, average * 0.001)
    return average, uniform


def _apply_scale_gravity(cloth, factor, enabled=True):
    if enabled and hasattr(cloth.settings, "effector_weights"):
        cloth.settings.effector_weights.gravity = max(0.001, min(200.0, factor))


def _track_object_scale(obj, props, first_factor=None, *, commit=True):
    current = _scale_measure(obj)
    if current <= 1e-12:
        raise ValueError("当前网格没有可用于尺寸校准的有效边或包围盒")
    old_reference = float(obj.get(SCALE_REFERENCE_KEY, 0.0))
    old_factor = float(obj.get(SCALE_FACTOR_KEY, 0.0))
    measure_version = int(obj.get(SCALE_MEASURE_VERSION_KEY, 0))
    if first_factor is not None:
        factor = max(0.001, min(200.0, first_factor))
        relative = 1.0
    elif measure_version != SCALE_MEASURE_VERSION:
        transform_scale, uniform = _uniform_transform_scale(obj)
        if uniform and abs(transform_scale - 1.0) > 0.001:
            factor = max(0.001, min(200.0, transform_scale))
        elif old_factor > 0.0:
            factor = max(0.001, min(200.0, old_factor))
        else:
            factor = max(0.001, min(200.0, first_factor if first_factor is not None else props.scale_manual_factor))
        relative = 1.0
    elif old_reference > 1e-12 and old_factor > 0.0:
        relative = current / old_reference
        factor = max(0.001, min(200.0, old_factor * relative))
    else:
        relative = 1.0
        factor = max(0.001, min(200.0, first_factor if first_factor is not None else props.scale_manual_factor))
    if commit:
        obj[SCALE_REFERENCE_KEY] = current
        obj[SCALE_FACTOR_KEY] = factor
        obj[SCALE_MEASURE_VERSION_KEY] = SCALE_MEASURE_VERSION
    props.scale_reference_length = current
    props.scale_relative_change = relative
    props.scale_current_factor = factor
    props.scale_source = obj
    return factor, relative


def _stored_scale_factor(obj, props):
    if obj is not None:
        if props.scale_auto_on_analysis or int(obj.get(SCALE_MEASURE_VERSION_KEY, 0)) != SCALE_MEASURE_VERSION:
            try:
                factor, _relative = _track_object_scale(obj, props)
                return factor
            except ValueError:
                pass
        value = float(obj.get(SCALE_FACTOR_KEY, 0.0))
        if value > 0.0:
            return value
    return 1.0


def _draw_scale_adaptation(layout, context, compact=False):
    props = context.scene.cloth_distance_advisor
    obj = context.active_object
    box = layout.box()
    if compact:
        box.prop(props, "fast_show_scale", text="模型尺寸适配（缩放后展开）", emboss=False,
                 icon='DISCLOSURE_TRI_DOWN' if props.fast_show_scale else 'DISCLOSURE_TRI_RIGHT')
        if not props.fast_show_scale:
            return
    else:
        box.label(text="模型尺寸适配", icon='FULLSCREEN_ENTER')
    if obj is None or obj.type != 'MESH':
        box.label(text="请选择需要模拟的网格", icon='INFO')
        return

    stored_reference = float(obj.get(SCALE_REFERENCE_KEY, 0.0))
    stored_factor = float(obj.get(SCALE_FACTOR_KEY, 0.0))
    legacy_measure = (stored_reference > 0.0
                      and int(obj.get(SCALE_MEASURE_VERSION_KEY, 0)) != SCALE_MEASURE_VERSION)
    transform_scale, uniform = _uniform_transform_scale(obj)
    auto_transform = (stored_reference <= 0.0 and uniform
                      and abs(transform_scale - 1.0) > 0.001)
    if stored_reference > 0.0 and stored_factor > 0.0:
        if legacy_measure:
            box.label(text="旧尺寸记录：请确认倍率并重新记录", icon='ERROR')
        else:
            box.label(text=f"已记录：标准尺寸的 {stored_factor:.4g} 倍", icon='CHECKMARK')
            current = _scale_measure(obj)
            relative = current / stored_reference if stored_reference > 1e-12 else 1.0
            if abs(relative - 1.0) > 0.02:
                box.label(text=f"检测到尺寸变化：约为上次的 {relative:.4g} 倍", icon='ERROR')
    else:
        if auto_transform:
            box.label(text=f"已自动识别：{transform_scale:.4g} 倍，无需填写", icon='CHECKMARK')
        else:
            box.label(text="Scale 已是 1：标准模型填 1；已应用十倍缩放填 10", icon='INFO')

    if not auto_transform:
        box.prop(props, "scale_manual_factor", text="当前绝对倍率")
    row = box.row(align=True)
    calibrate_text = "按识别结果记录" if auto_transform else "记录当前倍率"
    row.operator("cloth_distance.calibrate_scale", text=calibrate_text, icon='CHECKMARK')
    redetect = row.row(align=True)
    redetect.enabled = stored_reference > 0.0
    redetect.operator("cloth_distance.redetect_scale", text="缩放后重新适配", icon='FILE_REFRESH')
    if compact:
        return
    row = box.row(align=True)
    row.operator("cloth_distance.set_scale_one", icon='HOME')
    row.prop(props, "scale_auto_on_analysis", text="分析时自动追踪")
    box.prop(props, "scale_compensate_gravity")
    box.label(text="只补偿当前 Cloth 重力；不会修改 MMD 刚体", icon='INFO')
    _draw_report(box, props.scale_report, show_passes=True)


class CDA_Properties(PropertyGroup):
    fast_show_scale: BoolProperty(default=False, description="异常尺寸、整体缩放或需要重力补偿时展开")
    ui_mode: EnumProperty(
        name="界面模式",
        description="只控制面板显示，不会改变网格、物理参数、权重或缓存",
        items=(
            ('FAST', "极速", "极速模式：只显示核心步骤；每一步都要按提示选择正确对象和模式"),
            ('SIMPLE', "基础", "基础模式：按顺序显示常用操作与关键结果，适合日常使用"),
            ('PRO', "专业", "专业模式：显示全部分析数据、调节参数和复杂衣层工具"),
            ('DETECT', "检测", "检测修复模式：诊断穿模、卷边、抖动等问题，并提供对应处理建议"),
        ),
        default='FAST', update=_update_ui_mode)
    nearest_distance: FloatProperty(name="最近顶点距离", description="任意两个测量顶点之间的最小空间距离，用于发现重合点", subtype='DISTANCE', precision=6)
    min_edge_length: FloatProperty(name="最短边长度", description="测量范围内绝对最短的拓扑边，仅用于排错，不直接作为推荐基准", subtype='DISTANCE', precision=6)
    edge_p10: FloatProperty(name="边长第10百分位", description="比百分之十的边更短的分界值，是抗异常值的碰撞距离推荐基准", subtype='DISTANCE', precision=6)
    edge_median: FloatProperty(name="边长中位数", description="一半网格边比此值短，用于判断整体网格密度", subtype='DISTANCE', precision=6)
    measured_edges: IntProperty(name="测量边数", description="本次分析所包含的有效网格边数量", default=0)
    recommended_self: FloatProperty(name="建议自碰撞距离", description="建议写入布料自碰撞 Distance 的值，可在应用前手动调整", subtype='DISTANCE', precision=6)
    recommended_object: FloatProperty(name="建议物体碰撞距离", description="建议写入布料 Object Collision Distance 的值", subtype='DISTANCE', precision=6)
    measured_count: IntProperty(name="测量顶点数", description="本次分析所包含的顶点数量", default=0)
    used_selection: BoolProperty(name="仅选择", description="本次结果是否只来自编辑模式中选择的顶点", default=False)
    analysis_advice: StringProperty(name="距离分析建议", description="根据网格间距和密度分布生成的下一步处理建议", default="请先分析网格")
    analysis_source: PointerProperty(name="分析来源", description="生成当前距离建议的网格对象", type=bpy.types.Object)
    analysis_signature: StringProperty(name="分析指纹", description="用于检测网格、选择范围或变换是否在分析后发生变化", default="")
    scale_manual_factor: FloatProperty(
        name="当前绝对尺寸倍率", description="仅在物体 Scale 已应用为 1 时填写；例如已应用十倍缩放时填写 10",
        default=1.0, min=0.001, max=200.0, precision=3)
    scale_current_factor: FloatProperty(
        name="已记录尺寸倍率", description="当前活动衣服最近记录的绝对尺寸倍率",
        default=0.0, min=0.0, max=200.0, precision=3)
    scale_relative_change: FloatProperty(
        name="相对上次尺寸", description="当前网格代表尺寸与上次记录的比值",
        default=1.0, min=0.0, max=10000.0, precision=4)
    scale_reference_length: FloatProperty(
        name="当前尺寸基准", description="用于跟踪后续整体缩放变化的当前代表性网格边长",
        subtype='DISTANCE', default=0.0, min=0.0, precision=6)
    scale_compensate_gravity: BoolProperty(
        name="补偿布料重力", description="按绝对尺寸倍率调整这件 Cloth 的重力影响，不修改场景全局重力或 MMD 刚体",
        default=True)
    scale_auto_on_analysis: BoolProperty(
        name="重新分析时自动追踪", description="分析只预览变化。应用整套预设或重新适配时才写入倍率与可选重力补偿",
        default=True)
    scale_report: StringProperty(
        name="尺寸适配报告", description="当前衣服的尺寸校准、变化比例和重力补偿结果",
        default="首次使用：标准尺寸填 1；已整体放大十倍填 10")
    scale_source: PointerProperty(name="尺寸记录对象", type=bpy.types.Object)
    show_passed_checks: BoolProperty(name="显示通过项", description="在报告中显示检查正常的项目；关闭可让报告更简洁", default=False)
    preview_active: StringProperty(name="当前颜色预览", description="当前由插件显示的辅助颜色类型", default="")
    decoration_size_ratio: FloatProperty(
        name="最大相对尺寸",
        description="独立网格块包围盒对角线不超过衣服整体的此比例时，可作为装饰候选；结果必须预览确认",
        default=0.18, min=0.01, max=0.60, subtype='FACTOR', precision=3)
    decoration_vertex_ratio: FloatProperty(
        name="最大顶点占比",
        description="独立网格块顶点数不超过衣服总顶点的此比例时，可作为装饰候选",
        default=0.12, min=0.001, max=0.50, subtype='FACTOR', precision=3)
    ignore_decoration_candidates: BoolProperty(
        name="距离分析忽略装饰候选",
        description="分析整个网格时忽略 CA_Decoration_Candidates 中的顶点；编辑模式明确选择的顶点仍优先使用",
        default=True)
    decoration_component_count: IntProperty(
        name="候选网格块", description="最近一次扫描识别出的独立装饰网格块数量", default=0)
    decoration_vertex_count: IntProperty(
        name="候选顶点", description="最近一次扫描识别出的装饰候选顶点数量", default=0)
    decoration_report: StringProperty(
        name="装饰扫描报告", description="独立装饰网格块的扫描结果和后续处理建议", default="尚未扫描装饰网格")
    decoration_source: PointerProperty(
        name="跟随衣服", description="分离装饰后用于 Surface Deform 的目标衣服", type=bpy.types.Object, poll=_mesh_object_poll)
    self_factor: FloatProperty(
        name="自碰撞系数", description="建议距离占代表性网格间距的比例",
        default=0.18, min=0.02, max=0.49, precision=2, update=_refresh_distances)
    object_factor: FloatProperty(
        name="物体碰撞系数", description="物体碰撞距离占代表性网格间距的比例",
        default=0.08, min=0.02, max=0.49, precision=2, update=_refresh_distances)
    add_cloth_if_missing: BoolProperty(name="没有布料时自动添加", description="应用推荐值时，如果活动网格没有 Cloth 修改器则自动创建", default=True)
    simulation_purpose: EnumProperty(
        name="模拟用途", description="选择对象用途，只改变可选预设、流程提示和检查规则，不会立即修改模型",
        items=(
            ('WEARABLE', "穿戴", "衣服、裙子、披风等穿戴布料"),
            ('FREE_OBJECT', "自由物体", "落布、旗帜、窗帘或晾晒衣物"),
            ('HAIR_RIBBON', "毛发飘带", "发片、飘带和流苏"),
            ('NATURAL_SHEET', "自然薄片", "树叶、花瓣和纸片等薄片物体"),
        ), default='WEARABLE', update=_update_simulation_purpose)
    motion_mode: EnumProperty(
        name="运动方式", description="固定部分需要顶点组；完全自由不需要固定顶点",
        items=(
            ('PINNED', "固定部分", "使用固定顶点组，例如衣领、夹子位置、发根或叶柄"),
            ('FREE', "完全自由", "不绑定固定顶点，整个物体可受重力和风力自由运动"),
        ), default='PINNED')
    collision_environment: EnumProperty(
        name="碰撞环境", description="是否需要与身体、地面或其他物体碰撞；自碰撞独立保留",
        items=(
            ('REQUIRED', "需要碰撞体", "启用 Cloth 物体碰撞，并在流程中显示碰撞体步骤"),
            ('NONE', "无碰撞体", "关闭 Cloth 物体碰撞，跳过碰撞体步骤；自碰撞不受影响"),
        ), default='REQUIRED')
    wearable_preset: EnumProperty(
        name="服装预设", description="穿戴布料的经验参数起点",
        items=(
            ('SILK', "轻薄丝绸", "薄纱和丝绸"), ('LIGHT_TOP', "轻薄上衣/衬衫", "衬衣和雪纺上衣"),
            ('CASUAL_JACKET', "普通外套", "日常夹克、校服外套和普通外衣"),
            ('KNIT_TOP', "卫衣/针织衫", "较厚、柔软且阻尼较高的针织上衣"),
            ('STRUCTURED_JACKET', "西装/硬挺外套", "结构较硬的西装和制服外套"),
            ('SHORT_SKIRT', "短裙", "膝盖以上、运动范围较小的裙装"),
            ('KNEE_SKIRT', "及膝裙", "长度到膝盖附近的日常裙装"),
            ('PLEATED_SKIRT', "百褶裙", "较低自摩擦和更高稳定性的百褶裙"),
            ('FULL_SKIRT', "大摆裙/伞裙", "面积较大、需要更高碰撞质量的裙摆"),
            ('SKIRT', "普通裙装", "普通裙装通用起点"),
            ('LONG_SKIRT', "长裙", "长裙稳定起点"), ('HEAVY_SKIRT', "厚重长裙", "厚布裙摆"),
            ('DRESS', "连衣裙", "上身与裙摆相连"), ('HANFU_OUTER', "古风长外衣", "长袍和外衫"),
            ('WIDE_SLEEVE', "古风大袖", "宽袖和水袖"), ('CAPE', "披风/斗篷", "肩部固定的大面积布料"),
            ('ELASTIC', "贴身弹性衣物", "贴身和弹性服装"), ('COAT', "厚重外套", "厚重硬挺外衣"),
            ('LAYER_INNER', "多层衣服·内层", "先解算的内层"), ('LAYER_OUTER', "多层衣服·外层", "覆盖其他衣层"),
            ('CUSTOM', "当前自定义", "保留当前手动参数"), ('USER', "我的预设", "读取个人预设"),
        ), default='SKIRT', update=_update_wearable_preset)
    free_object_preset: EnumProperty(
        name="自由物体预设", description="落布、旗帜、窗帘和晾晒衣物的参数起点",
        items=(
            ('FREE_LIGHT', "轻薄布", "轻薄柔软布料"), ('FREE_COTTON', "普通棉布", "普通棉布和晾晒衣物"),
            ('FREE_HEAVY', "厚布", "较厚重布料"), ('FLAG', "旗帜", "固定一侧并承受风力"),
            ('CURTAIN', "窗帘/晾晒衣物", "上边或夹子位置固定"),
            ('CUSTOM', "当前自定义", "保留当前手动参数"), ('USER', "我的预设", "读取个人预设"),
        ), default='FREE_COTTON', update=_update_free_object_preset)
    hair_ribbon_preset: EnumProperty(
        name="毛发/飘带预设", description="片状头发、飘带和流苏的参数起点",
        items=(
            ('HAIR', "长发/发片", "长发片"), ('SHORT_HAIR', "短发片", "较短且稍硬的发片"),
            ('RIBBON', "飘带/围巾", "窄条柔软布料"), ('TASSEL', "流苏", "轻而柔软的流苏片"),
            ('CUSTOM', "当前自定义", "保留当前手动参数"), ('USER', "我的预设", "读取个人预设"),
        ), default='HAIR', update=_update_hair_ribbon_preset)
    natural_sheet_preset: EnumProperty(
        name="自然薄片预设", description="树叶、花瓣和纸片的参数起点",
        items=(
            ('LEAF', "树叶", "较硬、固定叶柄或随风飘落"), ('PETAL', "花瓣", "轻薄柔软的花瓣"),
            ('PAPER', "纸片", "结构较硬的纸片"),
            ('CUSTOM', "当前自定义", "保留当前手动参数"), ('USER', "我的预设", "读取个人预设"),
        ), default='LEAF', update=_update_natural_sheet_preset)
    cloth_preset: EnumProperty(
        name="服装预设",
        description="选择服装类型后自动准备材质、阻尼、质量、速度和距离系数；距离仍按当前网格重新计算",
        items=(
            ('SILK', "轻薄丝绸", "轻、柔软、低弯曲，适合薄纱和丝绸"),
            ('LIGHT_TOP', "轻薄上衣/衬衫", "适合衬衣、雪纺上衣和轻薄短上衣"),
            ('CASUAL_JACKET', "普通外套", "适合日常夹克、校服外套和普通外衣"),
            ('KNIT_TOP', "卫衣/针织衫", "较厚、柔软且阻尼较高，减少持续晃动"),
            ('STRUCTURED_JACKET', "西装/硬挺外套", "结构和弯曲刚度较高的西装或制服外套"),
            ('SHORT_SKIRT', "短裙", "适合膝盖以上、运动范围较小的裙装"),
            ('KNEE_SKIRT', "及膝裙", "适合长度到膝盖附近的日常裙装"),
            ('PLEATED_SKIRT', "百褶裙", "较低自摩擦并提高碰撞稳定性，适合百褶结构"),
            ('FULL_SKIRT', "大摆裙/伞裙", "更高碰撞质量，适合面积较大的裙摆"),
            ('SKIRT', "普通裙装", "普通短裙和中等长度裙装的通用起点"),
            ('LONG_SKIRT', "长裙", "降低自摩擦并提高稳定性，减少走动时挂腿卷起"),
            ('HEAVY_SKIRT', "厚重长裙", "更高质量、质量和弯曲刚度，适合厚布裙摆"),
            ('DRESS', "连衣裙", "兼顾上身与裙摆的中等柔软设置"),
            ('HANFU_OUTER', "古风长外衣", "适合长袍、外衫和较长下摆"),
            ('WIDE_SLEEVE', "古风大袖", "较轻、低弯曲、增加阻尼，适合宽袖和水袖"),
            ('CAPE', "披风/斗篷", "适合肩部固定的大面积悬挂布料"),
            ('RIBBON', "飘带/围巾", "轻而柔软，适合窄条布料"),
            ('HAIR', "长发/发片", "轻、阻尼较高，适合片状头发"),
            ('ELASTIC', "贴身弹性衣物", "较高结构刚度，适合贴身和弹性服装"),
            ('COAT', "厚重外套", "较重且不易弯折，适合厚外衣"),
            ('LAYER_INNER', "多层衣服·内层", "低摩擦、较稳定，适合先烘焙的贴身内层"),
            ('LAYER_OUTER', "多层衣服·外层", "更高质量，适合覆盖在其他衣服外面的层"),
            ('FREE_LIGHT', "轻薄布", "自由物体使用的轻薄布"),
            ('FREE_COTTON', "普通棉布", "自由物体使用的普通棉布"),
            ('FREE_HEAVY', "厚布", "自由物体使用的厚布"),
            ('FLAG', "旗帜", "固定一侧并承受风力"),
            ('CURTAIN', "窗帘/晾晒衣物", "上边或夹子位置固定"),
            ('SHORT_HAIR', "短发片", "较短且稍硬的发片"),
            ('TASSEL', "流苏", "轻而柔软的流苏片"),
            ('LEAF', "树叶", "固定叶柄或自由飘落的叶片"),
            ('PETAL', "花瓣", "轻薄柔软的花瓣"),
            ('PAPER', "纸片", "结构较硬的纸片"),
            ('CUSTOM', "当前自定义", "保留当前界面中的手动参数"),
            ('USER', "我的预设", "读取保存在 Blender 配置目录中的个人预设"),
        ), default='SKIRT', update=_update_cloth_preset)
    user_preset_selected: EnumProperty(
        name="我的预设", description="选择已经保存的个人服装预设",
        items=_user_preset_items, update=_update_user_preset)
    user_preset_name: StringProperty(
        name="预设名称", description="保存当前参数时使用的个人预设名称", default="")
    show_user_preset_tools: BoolProperty(
        name="个人预设管理", description="展开保存、读取和删除个人预设的工具", default=False)
    preset_mass: FloatProperty(
        name="顶点质量", description="每个布料顶点的质量；较大时运动更沉重", default=0.30, min=0.0, max=100.0, precision=3)
    preset_air_damping: FloatProperty(
        name="空气阻尼", description="空气对布料运动的减速程度；较高可减少飘动和抖动", default=1.0, min=0.0, max=10.0, precision=2)
    preset_tension: FloatProperty(
        name="拉伸刚度", description="抵抗被拉长的程度", default=15.0, min=0.0, max=10000.0)
    preset_compression: FloatProperty(
        name="压缩刚度", description="抵抗被压缩的程度", default=15.0, min=0.0, max=10000.0)
    preset_shear: FloatProperty(
        name="剪切刚度", description="抵抗斜向变形的程度", default=5.0, min=0.0, max=10000.0)
    preset_bending: FloatProperty(
        name="弯曲刚度", description="抵抗折弯的程度；越小越柔软，越大越硬挺", default=0.5, min=0.0, max=10000.0, precision=3)
    preset_spring_damping: FloatProperty(
        name="结构阻尼", description="拉伸、压缩和剪切弹簧的阻尼", default=5.0, min=0.0, max=50.0)
    preset_bending_damping: FloatProperty(
        name="弯曲阻尼", description="弯曲运动的阻尼，较高可减少边缘持续翻动", default=0.5, min=0.0, max=1000.0)
    preset_self_friction: FloatProperty(
        name="自碰撞摩擦", description="衣服自身表面相互滑动时的摩擦；过高可能让褶皱锁住", default=4.0, min=0.0, max=80.0)
    quality_preset: EnumProperty(
        name="解算质量预设",
        description="同时设置 Cloth Quality、Collision Quality 和 Speed；提高质量会增加烘焙时间",
        items=(
            ('PREVIEW', "快速预览", "Quality 6、碰撞 4、速度 1.0，适合短范围初步检查"),
            ('NORMAL', "普通稳定", "Quality 10、碰撞 6、速度 1.0，适合普通裙装和日常测试"),
            ('STABLE', "长裙/大袖稳定", "Quality 14、碰撞 8、速度 0.9，降低快速动作冲击和突然翻卷"),
            ('FINAL', "最终烘焙", "Quality 20、碰撞 10、速度 1.0，计算较慢但保持正常动画节奏"),
            ('CUSTOM', "自定义", "手动设置三项数值，不随预设自动改变"),
        ),
        default='NORMAL', update=_update_quality_preset)
    cloth_quality: IntProperty(
        name="质量步数", description="每帧布料约束的解算质量；复杂长裙和快速动作需要更高数值",
        default=10, min=1, max=80)
    cloth_collision_quality: IntProperty(
        name="碰撞质量", description="每步碰撞检测质量；数值过低可能先穿入再被突然推出",
        default=6, min=1, max=40)
    cloth_speed: FloatProperty(
        name="速率倍增", description="布料物理时间速度；1.0 为正常动画节奏，低于 1 会减慢布料运动而不是提高解算精度",
        default=1.0, min=0.1, max=2.0, precision=2)
    merge_distance: FloatProperty(
        name="合并距离",
        description="距离小于该值的选中顶点将被合并",
        default=0.0001,
        min=0.000001,
        soft_max=0.01,
        subtype='DISTANCE',
        unit='LENGTH',
        precision=6,
    )
    seam_report: StringProperty(
        name="潜在裂缝报告", description="默认状态下对边界、分离衣片和退化几何的检查结果",
        default="添加 Cloth 前即可运行；只标记候选位置，不会直接合并")
    seam_candidate_count: IntProperty(name="候选顶点", default=0, min=0)
    seam_pair_count: IntProperty(name="候选接缝", default=0, min=0)
    seam_recommended_distance: FloatProperty(
        name="建议合并距离", description="覆盖本次候选接缝的最小建议距离；确认标记正确后再使用",
        default=0.0, min=0.0, subtype='DISTANCE', unit='LENGTH', precision=6)
    seam_source: PointerProperty(name="裂缝检查对象", type=bpy.types.Object)
    health_report: StringProperty(name="体检报告", description="最近一次布料模拟体检的详细结果", default="尚未运行体检")
    health_errors: IntProperty(name="严重问题", description="可能直接导致模拟失败的问题数量", default=0)
    health_warnings: IntProperty(name="警告", description="可能降低模拟质量或稳定性的风险数量", default=0)
    health_passes: IntProperty(name="通过", description="本次体检通过的检查项数量", default=0)
    diagnose_symptom: EnumProperty(
        name="遇到的问题",
        description="选择模拟中看到的现象，插件会结合活动布料的当前参数给出排查顺序",
        items=(
            ('PENETRATION', "穿模", "衣服穿过身体、肢体或其他碰撞体"),
            ('CURLING', "卷边/突然翻起", "裙边、袖口或衣角被顶起并持续翻卷"),
            ('JITTER', "抖动/颤动", "布料局部持续快速抖动或弹跳"),
            ('INFLATED', "悬空/膨胀", "衣服离身体过远或像被充气"),
            ('TOO_SOFT', "太软/塌陷", "衣服支撑不足、拉长或过度贴身"),
            ('TOO_STIFF', "太硬/不自然", "衣服弯折困难或动作僵硬"),
            ('LAYER_STUCK', "多层衣服卡住", "内外层互相粘住、挂住或持续推挤"),
            ('WIND', "风力异常", "风吹不动、过猛或造成明显抖动"),
        ), default='PENETRATION')
    diagnose_report: StringProperty(
        name="问题诊断报告", description="根据所选症状和活动布料当前参数生成的处理建议",
        default="请选择带 Cloth 的布料并运行问题诊断")
    penetration_level: EnumProperty(
        name="检测程度",
        description="检测越精细，采样帧和顶点越多，CPU 用时越长；检测会分帧运行并可按 Esc 取消",
        items=(
            ('QUICK', "快速", "每约 10 帧检测一次，并抽样顶点；适合先排查长动画"),
            ('STANDARD', "标准", "每约 5 帧检测一次，检查较多顶点；建议日常使用"),
            ('PRECISE', "精细", "逐帧逐顶点检查；超密网格仍受安全上限保护，建议缩短帧范围"),
        ), default='QUICK')
    penetration_tolerance: FloatProperty(
        name="穿入容差", description="顶点进入碰撞表面超过此距离才算疑似穿模；过小会产生贴面误报",
        subtype='DISTANCE', default=0.001, min=0.00001, max=0.1, precision=6)
    penetration_report: StringProperty(
        name="逐帧检测报告", description="最近一次逐帧疑似穿模检测的结果",
        default="活动对象选择布料，同时选择一个或多个碰撞体")
    penetration_status: StringProperty(name="检测状态", default="尚未检测")
    penetration_worst_frame: IntProperty(name="最严重帧", default=0)
    penetration_worst_count: IntProperty(name="疑似顶点", default=0, min=0)
    penetration_vertices: StringProperty(name="问题顶点索引", default="")
    penetration_source: PointerProperty(name="检测布料", type=bpy.types.Object)
    penetration_mesh_signature: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mmd_frame_start: IntProperty(
        name="开始帧", description="把选中骨骼的 MMD 物理结果写入关键帧的第一帧",
        default=1, min=-1048574, max=1048574)
    mmd_frame_end: IntProperty(
        name="结束帧", description="把选中骨骼的 MMD 物理结果写入关键帧的最后一帧",
        default=250, min=-1048574, max=1048574)
    mmd_rigid_quality: EnumProperty(
        name="刚体解算质量",
        description="同时设置刚体世界的每帧子步数、求解器迭代次数和时间缩放；提高后烘焙会更慢",
        items=(
            ('PREVIEW', "快速预览", "子步 4、迭代 8，适合短范围初查"),
            ('MMD_DEFAULT', "MMD 默认", "子步 6、迭代 10，与 MMD Tools Update World 的默认值一致"),
            ('STABLE', "头发稳定", "子步 10、迭代 20，适合长发、辫子和较快动作"),
            ('HIGH', "高质量", "子步 15、迭代 30，计算较慢，适合最终烘焙"),
            ('CUSTOM', "自定义", "手动设置子步、迭代次数和时间缩放"),
        ), default='MMD_DEFAULT', update=_update_mmd_rigid_quality)
    mmd_substeps: IntProperty(
        name="每帧子步数", description="每帧内刚体世界细分计算的次数；动作越快或刚体越小通常需要越高",
        default=6, min=1, max=1000)
    mmd_iterations: IntProperty(
        name="求解器迭代", description="每个子步求解关节和碰撞约束的次数；过低会让长骨链松散或抖动",
        default=10, min=1, max=1000)
    mmd_time_scale: FloatProperty(
        name="时间缩放", description="刚体世界的时间速度；1.0 为正常动画速度，不应把它当成质量参数",
        default=1.0, min=0.0, max=10.0, precision=2)
    mmd_bake_report: StringProperty(
        name="MMD 骨骼烘焙报告", description="选中骨骼物理转关键帧及验证结果",
        default="请先开启 MMD 物理，确认头发会动，再选择头发骨链")
    mmd_bake_success: BoolProperty(name="选中骨骼烘焙成功", default=False)
    mmd_physics_needs_disable: BoolProperty(
        name="需要关闭 MMD 物理", description="选中骨骼已有关键帧，但 MMD 动态物理仍可能造成双重驱动",
        default=False)
    mmd_baked_action: StringProperty(name="烘焙动作", default="")
    mmd_baked_bones: StringProperty(name="已烘焙骨骼", default="")
    mmd_record_root: PointerProperty(type=bpy.types.Object, options={'HIDDEN', 'SKIP_SAVE'})
    mmd_record_armature: PointerProperty(type=bpy.types.Object, options={'HIDDEN', 'SKIP_SAVE'})
    mmd_record_action: PointerProperty(type=bpy.types.Action, options={'HIDDEN', 'SKIP_SAVE'})
    mmd_record_slot: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mmd_record_start: IntProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mmd_record_end: IntProperty(options={'HIDDEN', 'SKIP_SAVE'})
    test_frame_start: IntProperty(name="开始帧", description="测试烘焙的第一帧", default=1, min=-1048574, max=1048574)
    test_frame_end: IntProperty(name="结束帧", description="测试烘焙的最后一帧；短范围适合快速验证参数", default=50, min=1, max=1048574)
    cache_storage: EnumProperty(
        name="缓存方式",
        description="选择 Blender 内部缓存或工程旁的磁盘缓存，切换前先清除旧烘焙",
        items=(
            ('MEMORY', "内存/项目缓存", "使用 Blender 默认缓存方式，不指定外部磁盘目录"),
            ('DISK', "磁盘缓存", "保存工程后写入工程旁的 blendcache_工程名 文件夹"),
        ),
        default='MEMORY')
    cache_compression: EnumProperty(
        name="磁盘压缩",
        description="缓存文件压缩等级；压缩越高越省空间，但会增加处理时间",
        items=(
            ('NO', "不压缩", "写入较快，占用空间较多"),
            ('LIGHT', "轻度压缩", "在速度和空间之间取得平衡"),
            ('HEAVY', "高度压缩", "文件较小，但写入和读取更慢"),
        ),
        default='LIGHT')
    collider_preset: EnumProperty(
        name="碰撞体用途",
        description="根据碰撞体用途选择不同的厚度、摩擦和阻尼倾向",
        items=(
            ('CHARACTER', "角色/人体", "适合贴身衣物和角色身体，厚度较克制"),
            ('GROUND', "地面/静态物体", "适合地面和静态道具，摩擦与阻尼较高"),
            ('FAST', "快速运动物体", "为快速运动保留更大的碰撞缓冲距离"),
        ),
        default='CHARACTER',
    )
    collider_basis: FloatProperty(name="碰撞体第10百分位边长", description="选中碰撞网格边长的第10百分位，是厚度推荐基准", subtype='DISTANCE', precision=6)
    collider_count: IntProperty(name="碰撞体数量", description="本次分析包含的选中网格物体数量", default=0)
    collider_signature: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    collider_outer: FloatProperty(name="建议外部厚度", description="碰撞面法线外侧的缓冲距离，过大会让布料悬空", subtype='DISTANCE', default=0.001, min=0.001, max=1.0, precision=6)
    collider_inner: FloatProperty(name="建议内部厚度", description="碰撞面内侧的缓冲距离，主要用于软体并可帮助处理穿入内部的情况", subtype='DISTANCE', default=0.001, min=0.001, max=1.0, precision=6)
    collider_friction: FloatProperty(name="建议布料摩擦", description="布料沿碰撞体表面滑动时的摩擦；数值越大越不易滑动", default=5.0, min=0.0, max=80.0)
    collider_damping: FloatProperty(name="建议碰撞阻尼", description="碰撞时损失的运动能量；数值越大，反弹越弱", default=0.5, min=0.0, max=1.0)
    collider_use_culling: BoolProperty(name="单面碰撞", description="按照碰撞体法线处理单面碰撞，适合封闭且法线正确的实体", default=False)
    collider_use_normal: BoolProperty(name="使用法线", description="让布料碰撞冲量沿碰撞体法线方向作用，通常更稳定", default=True)
    collider_advice: StringProperty(name="碰撞体建议", description="根据碰撞体用途与网格密度生成的应用和排错建议", default="请先分析碰撞体")
    proxy_resolution: IntProperty(
        name="代理精度",
        description="碰撞代理最长边使用的大致体素数量；越高越贴合但计算更慢，通常 48 已足够",
        default=48, min=16, max=128)
    proxy_offset: FloatProperty(
        name="向外扩张",
        description="代理表面沿法线向外扩张的距离，用于覆盖小缺口；过大会把裙子顶起",
        subtype='DISTANCE', default=0.003, min=0.0, max=0.1, precision=5)
    proxy_status: StringProperty(
        name="代理状态", description="最近一次代理碰撞体生成、绑定或删除的结果",
        default="尚未生成代理碰撞体")
    wind_strength: FloatProperty(
        name="风力强度",
        description="测试风推动布料的力度；应从较小数值开始，裙摆几乎不动时再逐步增加",
        default=300.0, min=-100000.0, max=100000.0, soft_min=0.0, soft_max=2000.0)
    wind_noise: FloatProperty(
        name="随机扰动",
        description="让风力随时间产生轻微变化，便于观察裙摆连续碰撞；过大会导致剧烈抖动",
        default=1.0, min=0.0, max=10.0)
    wind_flow: FloatProperty(
        name="气流",
        description="风经过布料后的持续作用程度；静态测试通常保持默认值即可",
        default=1.0, min=0.0, max=10.0)
    wind_direction: EnumProperty(
        name="吹风方向",
        description="测试风在世界坐标中的方向；力场会自动放置在衣服相反一侧",
        items=(
            ('X_POS', "+X", "沿世界坐标正 X 方向吹风"),
            ('X_NEG', "-X", "沿世界坐标负 X 方向吹风"),
            ('Y_POS', "+Y", "沿世界坐标正 Y 方向吹风"),
            ('Y_NEG', "-Y", "沿世界坐标负 Y 方向吹风"),
        ),
        default='X_POS')
    garment_role: EnumProperty(
        name="服装层级",
        description="把所选网格标记为多层服装中的指定层；模拟会从数字较小的层开始",
        items=(
            ('BODY', "0 — 身体碰撞体", "不进行布料模拟，只作为所有服装层的基础碰撞体"),
            ('INNER', "1 — 内层衣服", "最先模拟的贴身服装"),
            ('MIDDLE', "2 — 中层衣服", "在内层烘焙完成后进行模拟"),
            ('OUTER', "3 — 外层衣服", "外袍、外套和披风等外层服装"),
            ('SLEEVE', "4 — 大袖/附件", "最后模拟的大袖、飘带或其他宽松附件"),
        ),
        default='INNER',
    )
    multilayer_report: StringProperty(name="多层检查报告", description="最近一次多层服装检查的结果", default="尚未检查多层服装")
    multilayer_errors: IntProperty(name="严重问题", description="会阻止自动逐层烘焙的问题数量", default=0)
    multilayer_warnings: IntProperty(name="警告", description="建议在正式模拟前确认的问题数量", default=0)
    weight_jump_threshold: FloatProperty(
        name="权重突变阈值",
        description="相邻顶点的固定权重差大于此值时记为突变；过硬的边界可能产生撕扯或僵硬折痕",
        default=0.75, min=0.05, max=1.0, precision=2)
    weight_report: StringProperty(name="权重检查报告", description="最近一次布料权重检查的详细结果", default="尚未检查布料权重")
    weight_errors: IntProperty(name="严重问题", description="固定组缺失或为空等会导致固定失效的问题数量", default=0)
    weight_warnings: IntProperty(name="警告", description="孤立固定点或权重突变等潜在风险数量", default=0)
    pin_group_name: StringProperty(name="当前固定组", description="活动 Cloth 修改器中设置的 Pin Group 名称", default="")
    pin_weighted_count: IntProperty(name="有权重顶点", description="固定组中权重大于零的顶点数量", default=0)
    pin_full_count: IntProperty(name="完全固定顶点", description="固定权重接近 1 的顶点数量", default=0)
    pin_group_edit_name: StringProperty(
        name="固定组名称",
        description="创建新固定组或重命名当前 Cloth 固定组时使用的名称",
        default="CA_Pin")
    fast_show_pin_name: BoolProperty(
        name="自定义固定组名称",
        description="展开极速模式的固定组名称输入；留空时优先沿用当前 Cloth 的有效固定组，否则使用 CA_Pin",
        default=False)
    fast_pin_group_name: StringProperty(
        name="固定组名称（可选）",
        description="极速模式使用的自定义固定组名称；留空时沿用当前有效固定组，没有时使用 CA_Pin",
        default="")
    pin_assign_weight: FloatProperty(
        name="指定权重",
        description="把编辑模式中选中的顶点加入固定组时写入的固定强度；0 为自由，1 为完全固定",
        default=1.0, min=0.0, max=1.0, precision=3)
    pin_smooth_iterations: IntProperty(
        name="平滑次数",
        description="对选中顶点的固定权重执行邻接平均的次数；次数越多，过渡越柔和",
        default=3, min=1, max=50)
    pin_recommend_type: EnumProperty(
        name="衣服类型",
        description="根据服装结构选择固定区域计算规则，先看颜色预览，确认后才写入固定组",
        items=(
            ('SKIRT', "半身裙/裙摆", "推荐腰口顶部区域，向下生成柔和过渡"),
            ('DRESS', "连衣裙/上衣连裙", "推荐肩领主固定区，并增加较弱的腰部稳定区"),
            ('TOP', "上衣/短外套", "推荐领口和肩部上方区域"),
            ('HANFU_OUTER', "古风长外衣/长袍", "推荐肩领区域，并对腰部提供较弱辅助固定"),
            ('HANFU_SLEEVE', "古风大袖/宽袖", "优先推荐靠近躯干的袖根与上部连接区"),
            ('CAPE', "披风/斗篷", "推荐领口和肩部顶部区域"),
            ('HAIR', "长发/发片", "推荐发根顶部区域"),
            ('PANTS', "裤装/裙裤", "推荐腰口顶部区域"),
            ('SCARF', "围巾/飘带", "推荐顶部或连接端区域"),
            ('GENERIC', "通用悬挂布料", "按物体最高处推荐固定区域"),
        ),
        default='SKIRT')
    pin_recommend_width: FloatProperty(
        name="推荐范围",
        description="固定候选区占物体高度的比例；数值越大，推荐区域越宽",
        default=0.10, min=0.02, max=0.35, subtype='FACTOR', precision=3)
    pin_recommend_falloff: FloatProperty(
        name="过渡范围",
        description="固定区向自由区衰减的高度比例；增加可减少固定边界的僵硬折痕",
        default=0.08, min=0.01, max=0.30, subtype='FACTOR', precision=3)
    pin_recommend_count: IntProperty(
        name="推荐顶点数", description="最近一次固定区域推荐中权重大于零的顶点数量", default=0)
    pin_recommend_report: StringProperty(
        name="固定点推荐说明", description="最近一次固定区域推荐的计算结果与使用建议", default="尚未计算固定区域")
    garment_a: PointerProperty(
        name="衣服 A",
        description="第一件参与层间关系的衣服；可使用吸管选择场景中的网格",
        type=bpy.types.Object, poll=_mesh_object_poll, update=_garment_pair_changed)
    garment_b: PointerProperty(
        name="衣服 B",
        description="第二件参与层间关系的衣服，必须与衣服 A 不同",
        type=bpy.types.Object, poll=_mesh_object_poll, update=_garment_pair_changed)
    garment_relation: EnumProperty(
        name="穿着关系",
        description="指定两件衣服在最终视觉中的内外顺序，内层会先模拟",
        items=(
            ('A_OUTSIDE', "A 在外，B 在内", "适合衣服 A 的下摆覆盖在衣服 B 外面"),
            ('B_OUTSIDE', "B 在外，A 在内", "适合衣服 B 覆盖衣服 A，或 A 塞在 B 里面"),
        ),
        default='A_OUTSIDE')
    garment_gap: FloatProperty(
        name="建议层间间距",
        description="两层衣服合计使用的碰撞缓冲距离；过小可能穿模，过大会产生悬空和鼓包",
        subtype='DISTANCE', default=0.002, min=0.002, max=1.0, precision=6,
        update=_garment_gap_changed)
    garment_friction: FloatProperty(
        name="层间摩擦",
        description="内层作为碰撞体时对外层衣服产生的摩擦；长下摆建议保持较低以免挂住",
        default=3.0, min=0.0, max=80.0)
    garment_relation_report: StringProperty(
        name="衣层关系报告",
        description="两件衣服的交叉、密度和建议层级分析结果",
        default="尚未分析衣层关系")
    hem_exclusion_name: StringProperty(
        name="下摆排除组名称",
        description="应急排除组选用的名称；组内面将不参与物体碰撞，因此可能穿透身体或其他物体",
        default="CA_NoCollision_Hem")


class CDA_OT_analyze(Operator):
    bl_idname = "cloth_distance.analyze"
    bl_label = "分析所选网格"
    bl_description = "只读分析当前网格或编辑模式所选顶点的间距，预览尺寸，不更改 Cloth 或权重"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        try:
            nearest, edge_min, edge_p10, edge_median, edge_count, count, selection_only = _measure(
                obj, ignore_decorations=props.ignore_decoration_candidates)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        # The 10th percentile remains sensitive to dense areas without allowing
        # one accidental micro-edge to collapse the recommendation.
        basis = edge_p10 if edge_p10 > 1e-12 else nearest
        props.nearest_distance = nearest
        props.min_edge_length = edge_min
        props.edge_p10 = edge_p10
        props.edge_median = edge_median
        props.measured_edges = edge_count
        props.measured_count = count
        props.used_selection = selection_only
        props.analysis_source = obj
        props.analysis_signature = _analysis_signature(obj, props.ignore_decoration_candidates)
        props.recommended_self = min(0.1, max(0.001, basis * props.self_factor))
        props.recommended_object = min(1.0, max(0.001, basis * props.object_factor))

        if props.scale_auto_on_analysis:
            stored = float(obj.get(SCALE_REFERENCE_KEY, 0.0)) > 0.0
            transform_scale, uniform = _uniform_transform_scale(obj)
            first_factor = None
            if not stored:
                first_factor = (transform_scale if uniform and abs(transform_scale - 1.0) > 0.001
                                else props.scale_manual_factor)
            try:
                factor, relative = _track_object_scale(obj, props, first_factor, commit=False)
            except ValueError as exc:
                props.scale_report = f"[警告] {exc}"
                factor, relative = None, 1.0
            if stored and abs(relative - 1.0) > 0.001:
                props.scale_report = (f"[检测] 当前网格是上次记录的 {relative:.4g} 倍\n"
                                      f"[结果] 当前绝对尺寸倍率：{factor:.4g}\n"
                                      "[下一步] 已重新计算距离；请清除旧缓存后短范围测试")
            elif not stored and factor is not None:
                inferred = uniform and abs(transform_scale - 1.0) > 0.001
                source = "对象变换缩放" if inferred else "填写倍率"
                props.scale_report = (f"[预览] 估计倍率 {factor:.4g}（来自{source}）\n"
                                      "[提示] 点击记录当前倍率后才写入网格")
            elif factor is not None:
                props.scale_report = f"[预览] 当前倍率 {factor:.4g}，未修改重力"

        advice = ["先应用建议值，再用 20–50 帧短范围测试穿模和悬空"]
        if nearest <= props.merge_distance:
            advice.insert(0, "先到“网格清理”按当前合并距离处理重合顶点，然后重新分析")
        if edge_p10 > 0.0 and edge_median / edge_p10 > 3.0:
            advice.append("边长差异较大：打开密度可视化，优先整理红蓝交界区域")
        if props.recommended_self >= edge_p10 * 0.45 and edge_p10 > 0.0:
            advice.append("自碰撞距离接近局部边长一半：若布料膨胀，请降低自碰撞系数")
        props.analysis_advice = "\n".join("[建议] " + item for item in advice)

        if nearest <= 1e-9:
            self.report({'WARNING'}, "检测到重合或极近顶点；建议先按距离合并顶点")
        else:
            scope = "所选顶点" if selection_only else "整个网格"
            self.report({'INFO'}, f"已分析{scope}：{count} 个顶点")
        return {'FINISHED'}


def _apply_quality_settings(cloth, props):
    cloth.settings.quality = props.cloth_quality
    cloth.settings.time_scale = props.cloth_speed
    cloth.collision_settings.collision_quality = props.cloth_collision_quality


def _apply_cloth_physics_settings(cloth, props):
    settings = cloth.settings
    settings.mass = props.preset_mass
    settings.air_damping = props.preset_air_damping
    settings.tension_stiffness = props.preset_tension
    settings.compression_stiffness = props.preset_compression
    settings.shear_stiffness = props.preset_shear
    settings.bending_stiffness = props.preset_bending
    settings.tension_damping = props.preset_spring_damping
    settings.compression_damping = props.preset_spring_damping
    settings.shear_damping = props.preset_spring_damping
    settings.bending_damping = props.preset_bending_damping
    cloth.collision_settings.self_friction = props.preset_self_friction
    _apply_quality_settings(cloth, props)


def _apply_simulation_mode(cloth, props):
    collision = cloth.collision_settings
    collision.use_collision = props.collision_environment == 'REQUIRED'
    if props.motion_mode == 'FREE':
        cloth.settings.vertex_group_mass = ""
        if hasattr(cloth.settings, "use_pin_cloth"):
            cloth.settings.use_pin_cloth = False


class CDA_OT_apply_quality_settings(Operator):
    bl_idname = "cloth_distance.apply_quality_settings"
    bl_label = "应用解算质量到布料"
    bl_description = "把当前质量步数、碰撞质量和速率倍增写入活动 Cloth；修改后需要清除旧缓存"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and _find_cloth(obj) is not None

    def execute(self, context):
        cloth = _find_cloth(context.active_object)
        props = context.scene.cloth_distance_advisor
        if not _can_edit_cloth(self, context.active_object):
            return {'CANCELLED'}
        _apply_quality_settings(cloth, props)
        self.report({'INFO'},
                    f"已应用：质量 {props.cloth_quality}，碰撞 {props.cloth_collision_quality}，速度 {props.cloth_speed:.2f}")
        return {'FINISHED'}


class CDA_OT_apply_cloth_preset(Operator):
    bl_idname = "cloth_distance.apply_cloth_preset"
    bl_label = "应用当前预设"
    bl_description = "为当前物体添加或更新 Cloth，覆盖物理参数和碰撞开关。完全自由会解除固定组。保留原距离，不清缓存"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH'

    def invoke(self, context, event):
        return _confirm_existing_cloth(self, context, event)

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _can_edit_cloth(self, obj):
            return {'CANCELLED'}
        if props.cloth_preset == 'USER' and props.user_preset_selected not in _load_user_presets():
            self.report({'ERROR'}, "尚未保存个人预设")
            return {'CANCELLED'}
        cloth = _find_cloth(obj) or obj.modifiers.new(name="Cloth", type='CLOTH')
        _apply_cloth_physics_settings(cloth, props)
        _apply_simulation_mode(cloth, props)
        _apply_scale_gravity(cloth, _stored_scale_factor(obj, props), props.scale_compensate_gravity)
        self.report({'INFO'}, f"已应用当前预设：质量 {props.cloth_quality}，碰撞 {props.cloth_collision_quality}")
        return {'FINISHED'}


class CDA_OT_view_cloth_preset(Operator):
    bl_idname = "cloth_distance.view_cloth_preset"
    bl_label = "所选预设参数"
    bl_description = "只读查看面板参数。选择衣服添加布料，需要固定时进入编辑模式选点，碰撞步骤另选身体，再选回衣服烘焙"
    bl_options = {'REGISTER'}

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        props = context.scene.cloth_distance_advisor
        layout = self.layout
        preset_name = CLOTH_PRESET_NAMES.get(props.cloth_preset, props.cloth_preset)
        if props.cloth_preset == 'USER' and props.user_preset_selected != '_NONE':
            preset_name = f"我的预设：{props.user_preset_selected}"
        layout.label(text=preset_name, icon='PRESET')

        material = layout.box()
        material.label(text="材质与阻尼")
        material.label(text=f"顶点质量：{props.preset_mass:.3f}  |  空气阻尼：{props.preset_air_damping:.2f}")
        material.label(text=f"拉伸：{props.preset_tension:.2f}  |  压缩：{props.preset_compression:.2f}")
        material.label(text=f"剪切：{props.preset_shear:.2f}  |  弯曲：{props.preset_bending:.3f}")
        material.label(text=f"结构阻尼：{props.preset_spring_damping:.2f}  |  弯曲阻尼：{props.preset_bending_damping:.2f}")
        material.label(text=f"自碰撞摩擦：{props.preset_self_friction:.2f}")

        solver = layout.box()
        solver.label(text="解算与距离")
        solver.label(text=f"质量步数：{props.cloth_quality}  |  碰撞质量：{props.cloth_collision_quality}")
        solver.label(text=f"速率倍增：{props.cloth_speed:.2f}")
        solver.label(text=f"自碰撞距离系数：{props.self_factor:.2f}  |  物体碰撞距离系数：{props.object_factor:.2f}")
        solver.label(text="绝对碰撞距离会按当前网格重新计算", icon='INFO')

    def execute(self, _context):
        return {'FINISHED'}


class CDA_OT_read_cloth_preset(Operator):
    bl_idname = "cloth_distance.read_cloth_preset"
    bl_label = "读取当前布料参数"
    bl_description = "从活动 Cloth 读取材质、阻尼、质量和速度到界面，方便调整后保存为个人预设"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and _find_cloth(obj) is not None

    def execute(self, context):
        cloth = _find_cloth(context.active_object)
        settings = cloth.settings
        props = context.scene.cloth_distance_advisor
        active_fields = {
            'WEARABLE': "wearable_preset", 'FREE_OBJECT': "free_object_preset",
            'HAIR_RIBBON': "hair_ribbon_preset", 'NATURAL_SHEET': "natural_sheet_preset",
        }
        setattr(props, active_fields[props.simulation_purpose], 'CUSTOM')
        props.preset_mass = settings.mass
        props.preset_air_damping = settings.air_damping
        props.preset_tension = settings.tension_stiffness
        props.preset_compression = settings.compression_stiffness
        props.preset_shear = settings.shear_stiffness
        props.preset_bending = settings.bending_stiffness
        props.preset_spring_damping = (settings.tension_damping + settings.compression_damping + settings.shear_damping) / 3.0
        props.preset_bending_damping = settings.bending_damping
        props.preset_self_friction = cloth.collision_settings.self_friction
        props.cloth_quality = settings.quality
        props.cloth_collision_quality = cloth.collision_settings.collision_quality
        props.cloth_speed = settings.time_scale
        self.report({'INFO'}, "已读取活动布料参数；距离系数保留当前界面值")
        return {'FINISHED'}


class CDA_OT_save_user_preset(Operator):
    bl_idname = "cloth_distance.save_user_preset"
    bl_label = "保存当前设置"
    bl_description = "把当前界面中的服装参数保存到 Blender 配置目录，可在其他工程中继续使用"
    bl_options = {'REGISTER'}

    def invoke(self, context, event):
        name = context.scene.cloth_distance_advisor.user_preset_name.strip()
        if name in _load_user_presets():
            return _confirm_change(self, context, event, "替换个人预设？", f"将覆盖“{name}”，其他工程也会使用更新后的设置。")
        return self.execute(context)

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        name = props.user_preset_name.strip()
        if not name or name == '_NONE':
            self.report({'ERROR'}, "请先输入个人预设名称")
            return {'CANCELLED'}
        try:
            data = _load_user_presets(strict=True)
            data[name] = _preset_payload_from_props(props)
            _save_user_presets(data)
            props.user_preset_selected = name
        except (OSError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, f"无法保存个人预设：{exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"已保存个人预设“{name}”")
        return {'FINISHED'}


class CDA_OT_delete_user_preset(Operator):
    bl_idname = "cloth_distance.delete_user_preset"
    bl_label = "删除所选预设"
    bl_description = "删除当前选择的个人预设；不会改变已经应用到模型上的布料参数"
    bl_options = {'REGISTER'}

    def invoke(self, context, event):
        name = context.scene.cloth_distance_advisor.user_preset_selected
        return _confirm_change(self, context, event, "删除个人预设？", f"将删除“{name}”，已应用的布料参数保持不变。")

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        name = props.user_preset_selected
        try:
            data = _load_user_presets(strict=True)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if name not in data:
            self.report({'ERROR'}, "没有可删除的个人预设")
            return {'CANCELLED'}
        del data[name]
        try:
            _save_user_presets(data)
            remaining = sorted(data, key=str.casefold)
            props.user_preset_selected = remaining[0] if remaining else '_NONE'
        except (OSError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, f"无法删除个人预设：{exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"已删除个人预设“{name}”")
        return {'FINISHED'}


class CDA_OT_calibrate_scale(Operator):
    standard: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    bl_idname = "cloth_distance.calibrate_scale"
    bl_label = "记录当前尺寸倍率"
    bl_description = "未应用的统一物体缩放会自动读取；Scale 已应用为 1 时使用填写的绝对倍率"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        transform_scale, uniform = _uniform_transform_scale(obj)
        if not _can_edit_cloth(self, obj):
            return {'CANCELLED'}
        has_record = float(obj.get(SCALE_REFERENCE_KEY, 0.0)) > 0.0
        factor_source = (transform_scale if not has_record and uniform
                         and abs(transform_scale - 1.0) > 0.001
                         else props.scale_manual_factor)
        try:
            factor, _relative = _track_object_scale(obj, props, 1.0 if self.standard else factor_source)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        cloth = _find_cloth(obj)
        if cloth is not None:
            _apply_scale_gravity(cloth, factor, props.scale_compensate_gravity)
        lines = [f"[通过] 已把当前网格校准为标准尺寸的 {factor:.4g} 倍"]
        if not self.standard and factor_source == transform_scale and not has_record and abs(transform_scale - 1.0) > 0.001:
            lines.append("[来源] 已直接读取未应用的统一物体缩放，无需手动填写")
        if props.scale_compensate_gravity and cloth is not None:
            lines.append(f"[应用] 当前 Cloth 重力影响：{factor:.4g}")
        elif cloth is None:
            lines.append("[提示] 当前尚无 Cloth；添加布料时会应用尺寸重力补偿")
        if not uniform:
            lines.extend(("[警告] 当前对象是非均匀缩放", "[处理] 应用缩放并检查网格是否变形，再重新校准"))
        elif abs(transform_scale - 1.0) > 0.001:
            lines.extend((f"[警告] 物体变换缩放仍为 {transform_scale:.4g}",
                          "[处理] 已保存倍率；现在按 Ctrl+A → 缩放，再点击重新检测并适配"))
        props.scale_report = "\n".join(lines)
        return {'FINISHED'}


class CDA_OT_redetect_scale(Operator):
    bl_idname = "cloth_distance.redetect_scale"
    bl_label = "重新检测并适配"
    bl_description = "比较当前网格与上次记录，推算新的绝对倍率，更新 Cloth 重力并重新分析碰撞距离"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'MESH'
                and float(obj.get(SCALE_REFERENCE_KEY, 0.0)) > 0.0)

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _can_edit_cloth(self, obj):
            return {'CANCELLED'}
        transform_scale, uniform = _uniform_transform_scale(obj)
        if 'FINISHED' not in bpy.ops.cloth_distance.analyze():
            return {'CANCELLED'}
        try:
            factor, relative = _track_object_scale(obj, props)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        cloth = _find_cloth(obj)
        if cloth is not None:
            _apply_scale_gravity(cloth, factor, props.scale_compensate_gravity)
        if cloth is not None:
            collision = cloth.collision_settings
            collision.distance_min = props.recommended_object
            collision.self_distance_min = props.recommended_self
        lines = [f"[检测] 当前尺寸是上次的 {relative:.4g} 倍",
                 f"[结果] 推算当前绝对倍率：{factor:.4g}",
                 "[应用] 已按当前网格重新计算碰撞距离"]
        if props.scale_compensate_gravity and cloth is not None:
            lines.append(f"[应用] 当前 Cloth 重力影响：{factor:.4g}")
        if not uniform:
            lines.extend(("[警告] 检测到非均匀缩放", "[处理] 不建议继续模拟；先应用缩放并检查网格"))
        elif abs(transform_scale - 1.0) > 0.001:
            lines.extend((f"[警告] 物体变换缩放仍为 {transform_scale:.4g}",
                          "[处理] 按 Ctrl+A → 缩放后再次检测；世界尺寸不变，不会丢失倍率记录"))
        lines.append("[下一步] 清除旧 Cloth 缓存，再进行短范围测试")
        props.scale_report = "\n".join(lines)
        return {'FINISHED'}


class CDA_OT_set_scale_one(Operator):
    bl_idname = "cloth_distance.set_scale_one"
    bl_label = "当前模型设为标准 1 倍"
    bl_description = "把当前网格登记为标准尺寸 1 倍并更新 Cloth 重力；不会缩放模型本身"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        props.scale_manual_factor = 1.0
        return bpy.ops.cloth_distance.calibrate_scale(standard=True)


class CDA_OT_apply(Operator):
    bl_idname = "cloth_distance.apply"
    bl_label = "仅应用碰撞距离"
    bl_description = "只写两项距离，保留原有开关、物理参数、重力和固定组。没有 Cloth 时按面板选项创建"
    bl_options = {'REGISTER', 'UNDO'}
    with_preset: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _can_edit_cloth(self, obj):
            return {'CANCELLED'}
        if self.with_preset and props.cloth_preset == 'USER' and props.user_preset_selected not in _load_user_presets():
            self.report({'ERROR'}, "请先选择有效的个人预设")
            return {'CANCELLED'}
        if props.measured_count < 2:
            self.report({'ERROR'}, "请先分析网格")
            return {'CANCELLED'}
        if props.analysis_source != obj:
            source_name = props.analysis_source.name if props.analysis_source else "未知对象"
            self.report({'ERROR'}, f"当前建议来自“{source_name}”，请重新分析活动网格")
            return {'CANCELLED'}
        if props.analysis_signature != _analysis_signature(obj, props.ignore_decoration_candidates):
            self.report({'ERROR'}, "网格、选择范围或物体变换已改变，请重新分析后再应用")
            return {'CANCELLED'}

        cloth = _find_cloth(obj)
        creating = cloth is None
        if creating:
            if not props.add_cloth_if_missing and not self.with_preset:
                self.report({'ERROR'}, "活动物体没有布料修改器")
                return {'CANCELLED'}
            cloth = obj.modifiers.new(name="Cloth", type='CLOTH')

        collision = cloth.collision_settings
        if creating or self.with_preset:
            collision.use_collision = props.collision_environment == 'REQUIRED'
            collision.use_self_collision = True
        collision.distance_min = props.recommended_object
        collision.self_distance_min = props.recommended_self
        if not self.with_preset:
            self.report({'INFO'}, "已写入两项碰撞距离，原有布料参数和固定组已保留")
            return {'FINISHED'}
        _apply_cloth_physics_settings(cloth, props)
        _apply_simulation_mode(cloth, props)
        _apply_scale_gravity(cloth, _stored_scale_factor(obj, props), props.scale_compensate_gravity)
        self.report({'INFO'},
                    f"已应用碰撞距离；质量 {props.cloth_quality}，碰撞 {props.cloth_collision_quality}，速度 {props.cloth_speed:.2f}")
        return {'FINISHED'}


class CDA_OT_merge_by_distance(Operator):
    bl_idname = "cloth_distance.merge_by_distance"
    bl_label = "按距离合并重合顶点"
    bl_description = ("清理模拟网格的重合顶点；物体模式处理所选网格，编辑模式只处理所选顶点\n"
                      "下一步：选择模拟对象，添加或更新布料")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'EDIT_MESH'} and any(obj.type == 'MESH' for obj in context.selected_objects)

    def invoke(self, context, event):
        scope = "编辑模式所选顶点" if context.mode == 'EDIT_MESH' else "所选网格的全部顶点"
        return _confirm_change(self, context, event, "按距离合并？", f"范围为{scope}。双层裙摆、花边和开襟可能被焊接。")

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        distance = props.merge_distance
        edit_mode = context.mode == 'EDIT_MESH'
        if edit_mode:
            objects = list(getattr(context, "objects_in_mode_unique_data", ()))
        else:
            # A mesh datablock shared by several selected objects is processed once.
            objects = []
            seen_meshes = set()
            for obj in context.selected_objects:
                if obj.type == 'MESH' and obj.data.as_pointer() not in seen_meshes:
                    objects.append(obj)
                    seen_meshes.add(obj.data.as_pointer())

        removed_total = 0
        processed = 0
        skipped = []
        for obj in objects:
            if obj.type != 'MESH':
                continue
            if not obj.is_editable or not obj.data.is_editable or obj.data.users > 1 or _cloth_locked(obj):
                skipped.append(f"{obj.name}（链接、共用或缓存锁定）")
                continue
            if obj.data.shape_keys is not None:
                skipped.append(f"{obj.name}（含形态键）")
                continue

            if edit_mode:
                bm = bmesh.from_edit_mesh(obj.data)
                verts = [vert for vert in bm.verts if vert.select and not vert.hide]
                if len(verts) < 2:
                    continue
                before = len(bm.verts)
                bmesh.ops.remove_doubles(bm, verts=verts, dist=distance)
                bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=True)
                after = len(bm.verts)
            else:
                bm = bmesh.new()
                try:
                    bm.from_mesh(obj.data)
                    before = len(bm.verts)
                    if before < 2:
                        continue
                    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=distance)
                    after = len(bm.verts)
                    bm.to_mesh(obj.data)
                    obj.data.update()
                finally:
                    bm.free()

            removed_total += before - after
            processed += 1

        if skipped:
            self.report({'WARNING'}, "已跳过：" + "、".join(skipped))
        if processed == 0:
            self.report({'WARNING'}, "没有可处理的顶点")
            return {'CANCELLED'}

        if props.analysis_source in objects:
            props.measured_count = 0
            props.measured_edges = 0
            props.analysis_signature = ""
            props.analysis_advice = "[建议] 网格已清理，请重新分析距离"

        self.report({'INFO'}, f"已处理 {processed} 个网格，合并 {removed_total} 个顶点")
        return {'FINISHED'}


def _ca_mesh_digest(obj, *, world=False):
    """Detect replaced topology or edited positions before using saved indices."""
    from array import array
    mesh = obj.data
    digest = hashlib.blake2b(digest_size=16)
    for elements, field, size, code in (
            (mesh.vertices, "co", 3, 'f'), (mesh.edges, "vertices", 2, 'i'),
            (mesh.loops, "vertex_index", 1, 'i'), (mesh.polygons, "loop_total", 1, 'i')):
        data = array(code, [0]) * (len(elements) * size)
        if data:
            elements.foreach_get(field, data)
        digest.update(len(data).to_bytes(8, "little"))
        digest.update(data)
    if world:
        digest.update(array('f', (v for row in obj.matrix_world for v in row)))
    return digest.hexdigest()


def _ca_mesh_writable(operator, obj, *, topology=False, preview=False):
    if not obj.is_editable or not obj.data.is_editable:
        operator.report({'WARNING'}, "链接对象或网格不可编辑，请先创建本地副本")
    elif obj.data.users - int(obj.data.use_fake_user) > 1:
        operator.report({'WARNING'}, "多个物体共用此网格，请先为当前物体建立单用户副本")
    elif topology and obj.data.shape_keys:
        operator.report({'WARNING'}, "网格含形态键，不能安全改变拓扑，请在副本上处理")
    elif not preview and _cloth_locked(obj):
        operator.report({'WARNING'}, "布料缓存已锁定，请先结束烘焙、清除已烘焙缓存或断开外部缓存")
    else:
        return True
    return False


def _checked_seam_pairs(operator, obj, props):
    if obj != props.seam_source or not props.get("_ca_seam_pairs"):
        operator.report({'WARNING'}, "请先在当前物体检查潜在裂缝")
        return []
    if obj.mode == 'EDIT':
        obj.update_from_editmode()
    if props.get("_ca_seam_digest") != _ca_mesh_digest(obj, world=True):
        operator.report({'WARNING'}, "网格或变换已经改变，请回到物体模式重新检查裂缝")
        return []
    return json.loads(props["_ca_seam_pairs"])


class CDA_OT_check_potential_seams(Operator):
    bl_idname = "cloth_distance.check_potential_seams"
    bl_label = "检查潜在裂缝"
    bl_description = "只读检查独立衣片的边界接缝与退化几何，不修改网格或顶点组。随后查看候选点并取消误选"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        mesh = obj.data
        props.seam_candidate_count = props.seam_pair_count = 0
        props.seam_source = None
        props.seam_recommended_distance = 0.0
        props.seam_report = ""
        for key in ("_ca_seam_pairs", "_ca_seam_digest"):
            if key in props:
                del props[key]
        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            bm.transform(obj.matrix_world)
            bm.verts.ensure_lookup_table()
            boundary = [vert for vert in bm.verts if any(edge.is_boundary for edge in vert.link_edges)]
            zero_edges = sum(1 for edge in bm.edges if edge.calc_length() <= 1e-10)
            zero_faces = sum(1 for face in bm.faces if face.calc_area() <= 1e-12)
            edge_lengths = sorted(edge.calc_length() for edge in bm.edges if edge.calc_length() > 1e-10)
            p10 = edge_lengths[min(len(edge_lengths) - 1, max(0, int(len(edge_lengths) * 0.10)))] if edge_lengths else 0.0

            component = {}
            component_id = 0
            for start in bm.verts:
                if start.index in component:
                    continue
                stack = [start]
                component[start.index] = component_id
                while stack:
                    current = stack.pop()
                    for edge in current.link_edges:
                        other = edge.other_vert(current)
                        if other.index not in component:
                            component[other.index] = component_id
                            stack.append(other)
                component_id += 1

            search_distance = props.merge_distance
            if p10 > 0.0:
                search_distance = max(search_distance, min(p10 * 0.12, props.merge_distance * 10.0))
            tree = KDTree(len(boundary))
            for slot, vert in enumerate(boundary):
                tree.insert(vert.co, slot)
            tree.balance()
            pairs = {}
            candidate_indices = set()
            for slot, vert in enumerate(boundary):
                for _co, other_slot, distance in tree.find_range(vert.co, search_distance):
                    if other_slot <= slot:
                        continue
                    other = boundary[other_slot]
                    if component.get(vert.index) == component.get(other.index):
                        continue
                    key = (min(vert.index, other.index), max(vert.index, other.index))
                    if len(pairs) >= 100000:
                        props.seam_report = "[警告] 候选接缝超过十万对，已停止检查\n[处理] 缩小候选搜索距离后重试"
                        self.report({'WARNING'}, "候选过多，请缩小搜索距离后重试")
                        return {'CANCELLED'}
                    pairs[key] = distance
                    candidate_indices.update(key)

            if pairs:
                props["_ca_seam_pairs"] = json.dumps(
                    [(a, b, distance) for (a, b), distance in pairs.items()], separators=(',', ':'))
                props["_ca_seam_digest"] = _ca_mesh_digest(obj, world=True)

            props.seam_candidate_count = len(candidate_indices)
            props.seam_pair_count = len(pairs)
            props.seam_recommended_distance = (max(pairs.values()) * 1.05) if pairs else 0.0
            props.seam_source = obj
            lines = [f"[检查] {component_id} 个独立网格块，{len(boundary)} 个开放边界顶点"]
            if zero_edges or zero_faces:
                lines.append(f"[严重] 发现 {zero_edges} 条零长度边、{zero_faces} 个零面积面")
                lines.append("[处理] 先清理退化几何，再判断接缝；退化面在模拟拉伸后可能表现为洞")
            if pairs:
                lines.append(f"[警告] 发现 {len(pairs)} 组跨独立网格块的近距离候选接缝，共 {len(candidate_indices)} 个顶点")
                lines.append(f"[处理] 推荐距离 {_display_length(context.scene, props.seam_recommended_distance)}，查看候选点后仅保留需要合并的成对选点")
                lines.append("[注意] 双层裙摆、花边和贴近装饰也可能被标记，不能未经确认直接合并")
            else:
                lines.append("[通过] 当前检测范围内没有发现跨独立网格块的近距离裂缝候选")
                lines.append("[说明] 同一连续网格内部的设计开口不会自动合并，以免误伤裙摆和领口")
            props.seam_report = "\n".join(lines)
        finally:
            bm.free()

        self.report({'INFO'}, f"裂缝检查完成：{props.seam_pair_count} 组候选接缝")
        return {'FINISHED'}


class CDA_OT_show_seam_candidates(Operator):
    bl_idname = "cloth_distance.show_seam_candidates"
    bl_label = "查看候选点"
    bl_description = "在刚检查的物体上进入顶点选择，选中可见候选点。请取消误选，仅保留要焊接的点对"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        props = context.scene.cloth_distance_advisor
        return (props.seam_source is not None and props.seam_source == context.active_object
                and context.mode in {'OBJECT', 'EDIT_MESH'} and props.seam_candidate_count > 0)

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        obj = props.seam_source
        pairs = _checked_seam_pairs(self, obj, props)
        if not pairs:
            return {'CANCELLED'}
        if context.mode == 'OBJECT':
            bpy.ops.object.select_all(action='DESELECT')
            obj.select_set(True)
            bpy.ops.object.mode_set(mode='EDIT')
        elif len(context.objects_in_mode) != 1:
            self.report({'WARNING'}, "请只编辑刚刚检查的衣服")
            return {'CANCELLED'}
        bpy.ops.mesh.select_mode(type='VERT')
        bpy.ops.mesh.select_all(action='DESELECT')
        bm = bmesh.from_edit_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        for a, b, _ in pairs:
            if not bm.verts[a].hide and not bm.verts[b].hide:
                bm.verts[a].select_set(True)
                bm.verts[b].select_set(True)
        bm.select_flush_mode()
        bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        self.report({'INFO'}, "已选中可见候选点，请取消误选并保留完整的点对")
        return {'FINISHED'}


class CDA_OT_merge_seam_candidates(Operator):
    bl_idname = "cloth_distance.merge_seam_candidates"
    bl_label = "合并选中点对"
    bl_description = "仅焊接两端都已选中、可见且在距离范围内的唯一候选对。会改变拓扑，支持撤销，操作后重新检查"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        props = context.scene.cloth_distance_advisor
        return (context.mode == 'EDIT_MESH' and props.seam_source == context.active_object
                and props.seam_candidate_count > 0 and len(context.objects_in_mode) == 1)

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "合并选中候选点对？",
                               "会焊接所选点对并改变网格拓扑，请确认已排除裙摆、花边及装饰。")

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        obj = props.seam_source
        if not _ca_mesh_writable(self, obj, topology=True):
            return {'CANCELLED'}
        pairs = _checked_seam_pairs(self, obj, props)
        if not pairs:
            return {'CANCELLED'}
        bm = bmesh.from_edit_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        bm.verts.index_update()
        selected = {v.index for v in bm.verts if v.select and not v.hide}
        matched = set()
        targets = {}
        for a, b, distance in pairs:
            if a not in selected or b not in selected or distance > props.seam_recommended_distance:
                continue
            if a in matched or b in matched:
                self.report({'WARNING'}, "一个点同时匹配多个点，请缩小距离或只选对应的两个端点")
                return {'CANCELLED'}
            matched.update((a, b))
            targets[bm.verts[b]] = bm.verts[a]
        if not targets:
            self.report({'WARNING'}, "没有选中距离范围内的完整候选点对，请先查看候选点")
            return {'CANCELLED'}
        before = len(bm.verts)
        bmesh.ops.weld_verts(bm, targetmap=targets)
        removed = before - len(bm.verts)
        bmesh.update_edit_mesh(obj.data, loop_triangles=True, destructive=True)
        props.seam_report = f"[已修改] 合并了 {removed} 对选中接缝点\n[处理] 回到物体模式重新检查，再短测20–50帧"
        del props["_ca_seam_pairs"]
        del props["_ca_seam_digest"]
        props.seam_candidate_count = 0
        props.seam_pair_count = 0
        self.report({'INFO'}, f"已合并 {removed} 个候选顶点；请重新检查并短帧测试")
        return {'FINISHED'}


def _confirm_existing_cloth(operator, context, event):
    obj = context.active_object
    cloth = _find_cloth(obj)
    if not cloth or _cloth_locked(obj):
        return operator.execute(context)
    message = f"更新 {obj.name} 的物理参数和碰撞设置。"
    if context.scene.cloth_distance_advisor.motion_mode == 'FREE' and cloth.settings.vertex_group_mass:
        message += "完全自由会解除当前固定组绑定。"
    return _confirm_change(operator, context, event, "应用整套预设？", message)


class CDA_OT_analyze_and_apply(Operator):
    bl_idname = "cloth_distance.analyze_and_apply"
    bl_label = "重新分析并应用"
    bl_description = ("分析当前网格，添加或更新 Cloth，并应用当前用途预设、运动方式和距离建议\n"
                      "后续步骤会根据是否固定、是否碰撞自动显示")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def invoke(self, context, event):
        return _confirm_existing_cloth(self, context, event)

    def execute(self, context):
        if not _can_edit_cloth(self, context.active_object):
            return {'CANCELLED'}
        try:
            if 'FINISHED' not in bpy.ops.cloth_distance.analyze():
                return {'CANCELLED'}
            if 'FINISHED' not in bpy.ops.cloth_distance.apply(with_preset=True):
                return {'CANCELLED'}
        except RuntimeError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, "当前网格已重新分析并应用布料碰撞建议")
        return {'FINISHED'}


class CDA_OT_full_check(Operator):
    bl_idname = "cloth_distance.full_check"
    bl_label = "运行完整检查"
    bl_description = "只读检查当前衣服的间距、布料和固定权重，不改重力、网格、权重或缓存"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        try:
            bpy.ops.cloth_distance.analyze()
            bpy.ops.cloth_distance.health_check()
            if _find_cloth(context.active_object) is not None:
                bpy.ops.cloth_distance.check_weights()
        except RuntimeError as exc:
            self.report({'WARNING'}, f"检查未完成：{exc}")
            return {'CANCELLED'}
        if _find_cloth(context.active_object) is None:
            props = context.scene.cloth_distance_advisor
            props.weight_report = "未设置布料，已跳过固定权重检查"
            props.pin_group_name = ""
            props.pin_weighted_count = props.pin_full_count = 0
        self.report({'INFO'}, "完整检查已完成，请查看距离、体检和权重报告")
        return {'FINISHED'}


class CDA_OT_health_check(Operator):
    bl_idname = "cloth_distance.health_check"
    bl_label = "运行布料模拟体检"
    bl_description = "只读检查活动衣服的网格、缩放、修改器、碰撞和距离风险，按报告逐项处理"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if obj.mode == 'EDIT':
            obj.update_from_editmode()

        errors = []
        warnings = []
        passes = []
        mesh = obj.data
        scale_error = max(abs(abs(value) - 1.0) for value in obj.scale)
        if scale_error > 0.001:
            warnings.append("物体缩放未应用，距离与厚度可能难以判断")
        else:
            passes.append("物体缩放正常")
        if obj.matrix_world.to_3x3().determinant() < 0.0:
            warnings.append("物体存在负缩放，建议检查法线方向")

        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            loose = sum(1 for vert in bm.verts if not vert.link_edges)
            non_manifold = sum(1 for edge in bm.edges if not edge.is_manifold)
            zero_edges = sum(1 for edge in bm.edges if edge.calc_length() <= 1e-10)
            zero_faces = sum(1 for face in bm.faces if face.calc_area() <= 1e-12)
        finally:
            bm.free()

        if loose:
            warnings.append(f"发现 {loose} 个孤立顶点")
        else:
            passes.append("无孤立顶点")
        if zero_edges or zero_faces:
            errors.append(f"发现退化几何：{zero_edges} 条零长度边，{zero_faces} 个零面积面")
        else:
            passes.append("无明显退化边或面")
        if non_manifold:
            warnings.append(f"发现 {non_manifold} 条边界/非流形边，请确认是否符合布料设计")
        else:
            passes.append("网格为封闭流形结构")

        try:
            nearest, _minimum, p10, median, _edge_count, _count, _selected = _measure(
                obj, respect_selection=False)
            if nearest <= props.merge_distance:
                errors.append("存在小于合并距离的重合或极近顶点")
            else:
                passes.append("未发现重合顶点")
            if p10 > 0.0 and median / p10 > 4.0:
                warnings.append("边长分布差异较大，模拟稳定性可能不均匀")
        except ValueError:
            errors.append("网格顶点不足，无法进行布料模拟")
            p10 = 0.0

        cloth = _find_cloth(obj)
        if cloth is None:
            warnings.append("尚未添加布料修改器")
        else:
            collision = cloth.collision_settings
            passes.append("已添加布料修改器")
            if cloth.settings.quality < 8:
                warnings.append(f"质量步数偏低（当前 {cloth.settings.quality}），运动时可能产生穿入、翻卷或杂乱褶皱")
            else:
                passes.append(f"质量步数为 {cloth.settings.quality}")
            if collision.collision_quality < 4:
                warnings.append(f"碰撞质量偏低（当前 {collision.collision_quality}），快速动作可能先穿入再被推出")
            else:
                passes.append(f"碰撞质量为 {collision.collision_quality}")
            if cloth.settings.time_scale > 1.05:
                warnings.append(f"速率倍增为 {cloth.settings.time_scale:.2f}，高于正常速度会增加穿模和翻卷风险")
            elif cloth.settings.time_scale < 0.75:
                warnings.append(f"速率倍增为 {cloth.settings.time_scale:.2f}，布料运动会明显慢于动画时间")
            else:
                passes.append(f"速率倍增为 {cloth.settings.time_scale:.2f}")
            if props.collision_environment == 'REQUIRED' and not collision.use_collision:
                warnings.append("当前选择需要碰撞体，但物体碰撞尚未启用")
            elif props.collision_environment == 'NONE' and collision.use_collision:
                warnings.append("当前选择无碰撞体，但物体碰撞仍然启用")
            elif props.collision_environment == 'NONE':
                passes.append("无碰撞体模式已关闭物体碰撞")
            if not collision.use_self_collision:
                warnings.append("自碰撞尚未启用")
            elif p10 > 0.0 and collision.self_distance_min > p10 * 0.49:
                warnings.append("自碰撞距离偏大，布料可能悬空或膨胀")

            cloth_index = list(obj.modifiers).index(cloth)
            if any(mod.type == 'SOLIDIFY' for mod in list(obj.modifiers)[:cloth_index]):
                warnings.append("实体化修改器位于布料之前，通常应放在布料之后")

        props.health_errors = len(errors)
        props.health_warnings = len(warnings)
        props.health_passes = len(passes)
        def resolve_health(issue):
            if "负缩放" in issue:
                return "物体模式按 Ctrl+A → 缩放，然后进入编辑模式用 Shift+N 重新计算外侧法线"
            if "缩放未应用" in issue:
                return "清除旧缓存，在物体模式按 Ctrl+A → 缩放，再重新分析距离"
            if "退化几何" in issue:
                return "先备份模型；编辑模式选择异常几何，合并重合点并删除零面积面"
            if "重合或极近顶点" in issue:
                return "打开“网格清理”，确认合并距离后点击“按距离合并重合顶点”"
            if "孤立顶点" in issue:
                return "编辑模式使用“选择 → 按特征全选 → 松散几何”，确认无用后删除"
            if "非流形" in issue:
                return "开放的裙摆边界可以保留；意外孔洞请在编辑模式补面或缝合后重查"
            if "边长分布" in issue:
                return "专业模式使用“网格密度可视化”，局部细分过疏区域或溶解过密边"
            if "顶点不足" in issue:
                return "确认选中的是衣服网格；至少需要两个有效顶点才能分析和模拟"
            if "尚未添加布料修改器" in issue:
                return "先运行“重新分析并应用”，插件会添加 Cloth 并写入推荐距离"
            if "质量步数偏低" in issue:
                return "在服装预设中提高质量步数；普通衣服建议至少 8，长裙或大袖建议 12–16"
            if "碰撞质量偏低" in issue:
                return "把碰撞质量提高到至少 4；快速动作或多层衣服建议 6–10"
            if "速率倍增" in issue:
                return "将速率倍增调回约 1.00；需要慢动作时再小幅降低，并清除缓存重测"
            if "需要碰撞体" in issue and "尚未启用" in issue:
                return "运行“重新分析并应用”，或在 Cloth 的碰撞设置中启用物体碰撞"
            if "无碰撞体" in issue and "仍然启用" in issue:
                return "运行“重新分析并应用”，插件会关闭物体碰撞；自碰撞会继续保留"
            if "自碰撞尚未启用" in issue:
                return "运行“重新分析并应用”，或在 Cloth 的碰撞设置中启用自碰撞"
            if "自碰撞距离偏大" in issue:
                return "重新分析网格距离并降低自碰撞距离；修改后清除缓存，先测试 20–50 帧"
            if "实体化修改器" in issue:
                return "在修改器列表中把 Solidify 移到 Cloth 后面，然后清除缓存重测"
            return None

        props.health_report = _paired_issue_report(errors, warnings, passes, resolve_health)
        # Findings are part of a successful check. ERROR aborts a calling bpy operator.
        level = 'WARNING' if errors or warnings else 'INFO'
        self.report({level}, f"体检完成：{len(errors)} 项必须处理，{len(warnings)} 项建议处理，{len(passes)} 项正常")
        return {'FINISHED'}


def _active_pin_group(obj):
    cloth = _find_cloth(obj)
    if cloth is None:
        return None, None
    name = getattr(cloth.settings, "vertex_group_mass", "")
    return cloth, obj.vertex_groups.get(name) if name else None


def _allow_pin_edit(operator, obj, name, *, require_selection=False):
    if not _ca_mesh_writable(operator, obj):
        return False
    if not name or len(name.encode("utf8")) > 63:
        operator.report({'WARNING'}, "请填写有效组名，长度不超过 63 个英文字符或 21 个汉字")
        return False
    if name in {"CA_Pin_Recommended", "CA_Seam_Candidates", DECORATION_GROUP, "CA_Penetration_Check"}:
        operator.report({'WARNING'}, "这是辅助组名称，请改用独立的固定组名")
        return False
    group = obj.vertex_groups.get(name)
    if group is not None and group.lock_weight:
        operator.report({'WARNING'}, f"“{name}”已锁定，请先解锁或改用新的固定组")
        return False
    rig = obj.find_armature()
    rigs = [m.object for m in obj.modifiers if m.type == 'ARMATURE' and m.object]
    if rig is not None and rig not in rigs:
        rigs.append(rig)
    if any(arm.data.bones.get(name) for arm in rigs):
        operator.report({'WARNING'}, f"“{name}”与骨骼同名，请改用独立的固定组，避免覆盖骨骼权重")
        return False
    if group:
        cloth = _find_cloth(obj)
        is_hem = operator.bl_idname == "cloth_distance.create_hem_exclusion"
        if cloth:
            exclusions = (cloth.collision_settings.vertex_group_self_collisions,
                          cloth.collision_settings.vertex_group_object_collisions)
            if name == exclusions[0] or (name == exclusions[1] and not is_hem):
                operator.report({'WARNING'}, "此顶点组已用于碰撞排除，请换一个组名")
                return False
            for setting in cloth.settings.bl_rna.properties:
                if (setting.identifier.startswith("vertex_group_")
                        and setting.identifier != "vertex_group_mass"
                        and getattr(cloth.settings, setting.identifier) == name):
                    operator.report({'WARNING'}, "此顶点组已用于其他布料属性，请换一个组名")
                    return False
    if require_selection:
        bm = bmesh.from_edit_mesh(obj.data)
        if not any(v.select and not v.hide for v in bm.verts):
            operator.report({'WARNING'}, "请先选择可见顶点，再修改权重")
            return False
    return True


def _assign_edit_weights(obj, group, weight=None, remove=False):
    bm = bmesh.from_edit_mesh(obj.data)
    deform = bm.verts.layers.deform.verify()
    selected = [vert for vert in bm.verts if vert.select and not vert.hide]
    for vert in selected:
        values = vert[deform]
        if remove:
            if group.index in values:
                del values[group.index]
        else:
            values[group.index] = weight
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
    return len(selected)


class CDA_OT_create_pin_group(Operator):
    bl_idname = "cloth_distance.create_pin_group"
    bl_label = "创建并绑定固定组"
    bl_description = "创建或复用指定名称的顶点组，绑定到 Cloth Pin Group；编辑模式下还会把所选顶点按指定权重加入"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        name = props.pin_group_edit_name.strip()
        if not _allow_pin_edit(self, obj, name, require_selection=obj.mode == 'EDIT'):
            return {'CANCELLED'}
        cloth = _find_cloth(obj)
        if cloth is None:
            cloth = obj.modifiers.new(name="Cloth", type='CLOTH')
        group = obj.vertex_groups.get(name) or obj.vertex_groups.new(name=name)
        cloth.settings.vertex_group_mass = group.name
        if hasattr(cloth.settings, "use_pin_cloth"):
            cloth.settings.use_pin_cloth = True
        assigned = 0
        if obj.mode == 'EDIT':
            assigned = _assign_edit_weights(obj, group, props.pin_assign_weight)
        props.pin_group_name = group.name
        self.report({'INFO'}, f"已创建并绑定“{group.name}”" + (f"，写入 {assigned} 个选中顶点" if assigned else ""))
        return {'FINISHED'}


class CDA_OT_fast_bind_pin_group(Operator):
    bl_idname = "cloth_distance.fast_bind_pin_group"
    bl_label = "绑定所选固定顶点"
    bl_description = ("固定部分模式：在编辑模式选中需要固定的顶点，再写入并绑定固定组\n"
                      "例如衣领、夹子位置、发根或叶柄")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == 'EDIT_MESH' and obj is not None and obj.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        cloth = _find_cloth(obj)
        requested = props.fast_pin_group_name.strip() if props.fast_show_pin_name else ""
        if requested:
            name = requested
        else:
            current_name = getattr(cloth.settings, "vertex_group_mass", "") if cloth else ""
            name = current_name if current_name and obj.vertex_groups.get(current_name) is not None else "CA_Pin"
        if not _allow_pin_edit(self, obj, name, require_selection=True):
            return {'CANCELLED'}
        if cloth is None:
            cloth = obj.modifiers.new(name="Cloth", type='CLOTH')
        group = obj.vertex_groups.get(name) or obj.vertex_groups.new(name=name)
        cloth.settings.vertex_group_mass = group.name
        if hasattr(cloth.settings, "use_pin_cloth"):
            cloth.settings.use_pin_cloth = True
        assigned = _assign_edit_weights(obj, group, props.pin_assign_weight)
        props.pin_group_name = group.name
        self.report({'INFO'}, f"已沿用并绑定“{group.name}”，写入 {assigned} 个所选顶点")
        return {'FINISHED'}


class CDA_OT_rename_pin_group(Operator):
    bl_idname = "cloth_distance.rename_pin_group"
    bl_label = "重命名当前固定组"
    bl_description = "重命名 Cloth 当前使用的固定顶点组，并同步更新 Cloth 的 Pin Group 引用"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and _active_pin_group(obj)[1] is not None

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        cloth, group = _active_pin_group(obj)
        name = props.pin_group_edit_name.strip()
        if not _allow_pin_edit(self, obj, group.name) or not _allow_pin_edit(self, obj, name):
            return {'CANCELLED'}
        existing = obj.vertex_groups.get(name)
        if existing is not None and existing != group:
            self.report({'ERROR'}, f"顶点组“{name}”已经存在")
            return {'CANCELLED'}
        group.name = name
        cloth.settings.vertex_group_mass = group.name
        props.pin_group_name = group.name
        self.report({'INFO'}, f"固定组已重命名为“{group.name}”")
        return {'FINISHED'}


class CDA_OT_assign_pin_vertices(Operator):
    bl_idname = "cloth_distance.assign_pin_vertices"
    bl_label = "添加/更新所选顶点"
    bl_description = "在编辑模式中，把所选顶点加入当前 Cloth 固定组并写入指定权重"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == 'EDIT_MESH' and obj is not None and _active_pin_group(obj)[1] is not None

    def execute(self, context):
        obj = context.active_object
        group = _active_pin_group(obj)[1]
        props = context.scene.cloth_distance_advisor
        if not _allow_pin_edit(self, obj, group.name, require_selection=True):
            return {'CANCELLED'}
        count = _assign_edit_weights(obj, group, props.pin_assign_weight)
        self.report({'INFO'}, f"已更新 {count} 个顶点的固定权重")
        return {'FINISHED'}


class CDA_OT_remove_pin_vertices(Operator):
    bl_idname = "cloth_distance.remove_pin_vertices"
    bl_label = "移除所选顶点"
    bl_description = "在编辑模式中，把所选顶点从当前 Cloth 固定组移除；不会删除顶点或固定组"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == 'EDIT_MESH' and obj is not None and _active_pin_group(obj)[1] is not None

    def execute(self, context):
        obj = context.active_object
        group = _active_pin_group(obj)[1]
        if not _allow_pin_edit(self, obj, group.name, require_selection=True):
            return {'CANCELLED'}
        count = _assign_edit_weights(obj, group, remove=True)
        self.report({'INFO'}, f"已从固定组移除 {count} 个选中顶点")
        return {'FINISHED'}


class CDA_OT_smooth_pin_weights(Operator):
    bl_idname = "cloth_distance.smooth_pin_weights"
    bl_label = "平滑所选固定权重"
    bl_description = "对编辑模式选中顶点进行邻接权重平均，缓和固定区与自由区之间的突变"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == 'EDIT_MESH' and obj is not None and _active_pin_group(obj)[1] is not None

    def execute(self, context):
        obj = context.active_object
        group = _active_pin_group(obj)[1]
        if not _allow_pin_edit(self, obj, group.name, require_selection=True):
            return {'CANCELLED'}
        iterations = context.scene.cloth_distance_advisor.pin_smooth_iterations
        bm = bmesh.from_edit_mesh(obj.data)
        deform = bm.verts.layers.deform.verify()
        selected = [vert for vert in bm.verts if vert.select and not vert.hide]
        neighborhoods = {v: [edge.other_vert(v) for edge in v.link_edges if not edge.other_vert(v).hide]
                         for v in selected}
        group_index = group.index
        for _step in range(iterations):
            updated = {}
            for vert, neighbors in neighborhoods.items():
                if neighbors:
                    current = vert[deform].get(group_index, 0.0)
                    average = sum(other[deform].get(group_index, 0.0) for other in neighbors) / len(neighbors)
                    updated[vert] = (current + average) * 0.5
            for vert, value in updated.items():
                if value > 0.0 or group_index in vert[deform]:
                    vert[deform][group_index] = value
        bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        self.report({'INFO'}, f"已对 {len(selected)} 个顶点平滑 {iterations} 次")
        return {'FINISHED'}


def _smooth_step(value):
    value = max(0.0, min(1.0, value))
    return value * value * (3.0 - 2.0 * value)


def _pin_top_weight(z, width, falloff):
    core = 1.0 - width
    if z >= core:
        return 1.0
    if z <= core - falloff:
        return 0.0
    return _smooth_step((z - (core - falloff)) / falloff)


def _pin_band_weight(z, center, half_width, falloff, strength):
    distance = abs(z - center)
    if distance <= half_width:
        return strength
    if distance >= half_width + falloff:
        return 0.0
    return strength * (1.0 - _smooth_step((distance - half_width) / falloff))


def _recommended_pin_weights(obj, garment_type, width, falloff):
    world = obj.matrix_world
    points = [world @ vertex.co for vertex in obj.data.vertices]
    if not points:
        return []
    min_z = min(point.z for point in points)
    max_z = max(point.z for point in points)
    min_x = min(point.x for point in points)
    max_x = max(point.x for point in points)
    height = max(max_z - min_z, 1e-8)
    half_x = max((max_x - min_x) * 0.5, 1e-8)
    center_x = (min_x + max_x) * 0.5
    values = []
    for point in points:
        z = (point.z - min_z) / height
        x = abs(point.x - center_x) / half_x
        top = _pin_top_weight(z, width, falloff)
        if garment_type in {'SKIRT', 'PANTS', 'CAPE', 'HAIR', 'SCARF', 'GENERIC'}:
            weight = top
        elif garment_type == 'TOP':
            shoulder = _pin_band_weight(z, 0.82, width * 0.45, falloff, 0.85)
            weight = max(top, shoulder * (0.55 + 0.45 * min(x, 1.0)))
        elif garment_type == 'DRESS':
            waist = _pin_band_weight(z, 0.58, width * 0.35, falloff, 0.55)
            weight = max(top, waist)
        elif garment_type == 'HANFU_OUTER':
            waist = _pin_band_weight(z, 0.56, width * 0.40, falloff, 0.45)
            shoulder = _pin_band_weight(z, 0.82, width * 0.45, falloff, 0.80)
            weight = max(top, waist, shoulder)
        elif garment_type == 'HANFU_SLEEVE':
            root_height = _pin_band_weight(z, 0.72, width * 0.75, falloff, 0.90)
            toward_body = _smooth_step(max(0.0, 1.0 - x))
            weight = max(top * 0.65, root_height * toward_body)
        else:
            weight = top
        values.append(max(0.0, min(1.0, weight)))
    return values


_CA_PREVIEW = "_ca_preview_v2"


def _preview_attribute(mesh, kind):
    """Never infer ownership from a conventional artist-facing attribute name."""
    state = mesh.get(_CA_PREVIEW)
    if state is None or state.get("kind") != kind:
        return None
    name = state.get("name", "")
    attr = mesh.color_attributes.get(name) if name.startswith("CA_preview_") else None
    if attr and attr.domain == 'POINT' and attr.data_type == 'FLOAT_COLOR':
        return attr
    return None


def _start_color_preview(context, obj, kind):
    mesh = obj.data
    previous = mesh.get(_CA_PREVIEW)
    if previous is not None:
        old = _preview_attribute(mesh, previous.get("kind"))
        if old is not None:
            mesh.color_attributes.remove(old)
    else:
        active = mesh.color_attributes.active_color
        views = {}
        if context.screen:
            for area in context.screen.areas:
                if area.type == 'VIEW_3D':
                    space = area.spaces.active
                    views[str(space.as_pointer())] = {
                        "type": space.shading.type, "color": space.shading.color_type,
                        "overlay": space.overlay.show_overlays}
        mesh[_CA_PREVIEW] = {"previous": active.name if active else "", "views": views}
    attribute = mesh.color_attributes.new(name="CA_preview_" + uuid.uuid4().hex,
                                          type='FLOAT_COLOR', domain='POINT')
    mesh[_CA_PREVIEW]["name"] = attribute.name
    mesh[_CA_PREVIEW]["kind"] = kind
    return attribute


def _end_color_preview(context, mesh, *, restore_views=True):
    state = mesh.get(_CA_PREVIEW)
    if state is None:
        return False
    attr = _preview_attribute(mesh, state.get("kind"))
    if attr is not None:
        mesh.color_attributes.remove(attr)
    previous = mesh.color_attributes.get(state.get("previous", ""))
    if previous is not None:
        mesh.color_attributes.active_color_index = mesh.color_attributes.find(previous.name)
    if restore_views and context.screen:
        for area in context.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            space = area.spaces.active
            saved = state.get("views", {}).get(str(space.as_pointer()))
            if saved and space.shading.type == 'SOLID' and space.shading.color_type == 'VERTEX':
                space.shading.color_type = saved["color"]
                space.shading.type = saved["type"]
                space.overlay.show_overlays = bool(saved["overlay"])
            area.tag_redraw()
    del mesh[_CA_PREVIEW]
    mesh.update()
    return True


def _activate_color_attribute_preview(context, obj, attribute):
    """Make a mesh color attribute visible regardless of the previous viewport shading mode."""
    mesh = obj.data
    try:
        mesh.color_attributes.active_color = attribute
    except (AttributeError, TypeError):
        mesh.color_attributes.active_color_index = mesh.color_attributes.find(attribute.name)
    mesh.update()
    if context.screen:
        for area in context.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            space = area.spaces.active
            try:
                space.shading.type = 'SOLID'
                space.shading.color_type = 'VERTEX'
                space.overlay.show_overlays = True
            except (AttributeError, TypeError):
                pass
            area.tag_redraw()


def _pin_preview_signature(obj, props):
    return repr((_ca_mesh_digest(obj, world=True), props.pin_recommend_type,
                 props.pin_recommend_width, props.pin_recommend_falloff))


def _show_pin_recommendation(context, obj, weights):
    mesh = obj.data
    attribute = _start_color_preview(context, obj, "PIN")
    mesh[_CA_PREVIEW]["signature"] = _pin_preview_signature(obj, context.scene.cloth_distance_advisor)
    for index, item in enumerate(attribute.data):
        weight = weights[index]
        item.color = (weight, 0.25 + 0.75 * (1.0 - weight), 1.0 - weight, 1.0)
    _activate_color_attribute_preview(context, obj, attribute)


class CDA_OT_recommend_pin_area(Operator):
    bl_idname = "cloth_distance.recommend_pin_area"
    bl_label = "计算并预览推荐区域"
    bl_description = "按服装类型和世界 Z 高度显示固定区颜色预览，不改顶点组。检查预览后再确认绑定"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _ca_mesh_writable(self, obj):
            return {'CANCELLED'}
        weights = _recommended_pin_weights(
            obj, props.pin_recommend_type, props.pin_recommend_width, props.pin_recommend_falloff)
        if not weights:
            self.report({'ERROR'}, "活动网格没有可推荐的顶点")
            return {'CANCELLED'}
        selected = sum(weight > 1e-4 for weight in weights)
        if not selected:
            self.report({'WARNING'}, "没有有效固定区域，请检查世界 Z 高度和服装朝向")
            return {'CANCELLED'}
        _show_pin_recommendation(context, obj, weights)
        props.pin_recommend_count = selected
        props.preview_active = "固定点推荐"
        props.pin_recommend_report = (
            f"已为“{obj.name}”推荐 {selected}/{len(weights)} 个候选顶点。"
            "青蓝色为自由区，黄红色为强固定区；确认前请旋转模型检查肩、腰或连接端是否合理。")
        self.report({'INFO'}, f"已预览 {selected} 个候选点，未更改固定组")
        return {'FINISHED'}


class CDA_OT_confirm_pin_recommendation(Operator):
    bl_idname = "cloth_distance.confirm_pin_recommendation"
    bl_label = "确认创建并绑定固定组"
    bl_description = "将当前预览写入指定固定组并绑定到 Cloth。已有同名组将全量替换，请先核对组名与预览"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'
                and _preview_attribute(obj.data, "PIN") is not None)

    def invoke(self, context, event):
        props = context.scene.cloth_distance_advisor
        name = props.pin_group_edit_name.strip()
        if not _allow_pin_edit(self, context.active_object, name):
            return {'CANCELLED'}
        if context.active_object.vertex_groups.get(name) is not None:
            return _confirm_change(self, context, event, f"覆盖固定组“{name}”？",
                                   "现有权重将全部替换为预览结果，并将此组绑定到布料。")
        return self.execute(context)

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        name = props.pin_group_edit_name.strip()
        if not _allow_pin_edit(self, obj, name):
            return {'CANCELLED'}
        if (not _preview_attribute(obj.data, "PIN")
                or obj.data[_CA_PREVIEW].get("signature") != _pin_preview_signature(obj, props)):
            self.report({'WARNING'}, "网格、变换或推荐参数已变更，请先重新预览")
            return {'CANCELLED'}
        weights = _recommended_pin_weights(obj, props.pin_recommend_type,
                                           props.pin_recommend_width, props.pin_recommend_falloff)
        if not any(weight > 1e-4 for weight in weights):
            self.report({'ERROR'}, "没有有效的固定点推荐，请先计算")
            return {'CANCELLED'}
        target = obj.vertex_groups.get(name) or obj.vertex_groups.new(name=name)
        target.remove(range(len(obj.data.vertices)))
        by_weight = {}
        for index, weight in enumerate(weights):
            if weight > 1e-4:
                by_weight.setdefault(weight, []).append(index)
        for weight, indices in by_weight.items():
            target.add(indices, weight, 'REPLACE')
        count = sum(map(len, by_weight.values()))
        cloth = _find_cloth(obj) or obj.modifiers.new(name="Cloth", type='CLOTH')
        cloth.settings.vertex_group_mass = target.name
        if hasattr(cloth.settings, "use_pin_cloth"):
            cloth.settings.use_pin_cloth = True
        props.pin_group_name = target.name
        props.pin_weighted_count = count
        props.pin_full_count = sum(weight >= 0.999 for weight in weights)
        _end_color_preview(context, obj.data)
        props.preview_active = ""
        props.pin_recommend_report = f"已将 {count} 个推荐顶点写入并绑定正式固定组“{target.name}”。建议继续运行权重检查。"
        self.report({'INFO'}, f"已确认并绑定“{target.name}”：{count} 个顶点")
        return {'FINISHED'}


class CDA_OT_check_weights(Operator):
    bl_idname = "cloth_distance.check_weights"
    bl_label = "检查布料权重"
    bl_description = "只读检查活动衣服的固定组、空组、孤立固定点和相邻权重突变，请按报告逐项处理"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if obj.mode == 'EDIT':
            obj.update_from_editmode()
        cloth = _find_cloth(obj)
        errors = []
        warnings = []
        passes = []
        props.pin_group_name = ""
        props.pin_weighted_count = 0
        props.pin_full_count = 0
        if cloth is None:
            errors.append("活动网格没有 Cloth 修改器")
        else:
            settings = cloth.settings
            pin_name = getattr(settings, "vertex_group_mass", "")
            props.pin_group_name = pin_name
            if not pin_name:
                if props.motion_mode == 'FREE':
                    passes.append("完全自由模式无需固定顶点组")
                else:
                    warnings.append("当前选择固定部分，但没有设置固定组")
            else:
                group, weights = _vertex_group_weights(obj, pin_name)
                if group is None:
                    errors.append(f"固定组“{pin_name}”不存在")
                else:
                    weighted = [index for index, weight in enumerate(weights) if weight > 1e-6]
                    full = [index for index, weight in enumerate(weights) if weight >= 0.999]
                    props.pin_weighted_count = len(weighted)
                    props.pin_full_count = len(full)
                    if not weighted:
                        errors.append(f"固定组“{pin_name}”为空或全部权重为零")
                    else:
                        passes.append(f"固定组“{pin_name}”包含 {len(weighted)} 个有权重顶点")
                    if hasattr(settings, "use_pin_cloth") and not settings.use_pin_cloth:
                        warnings.append("已经指定固定组，但 Cloth 的固定功能没有启用")

                    neighbors = [set() for _ in obj.data.vertices]
                    jumps = 0
                    for edge in obj.data.edges:
                        a, b = edge.vertices
                        neighbors[a].add(b)
                        neighbors[b].add(a)
                        if abs(weights[a] - weights[b]) > props.weight_jump_threshold:
                            jumps += 1
                    isolated = sum(
                        1 for index in full
                        if neighbors[index] and not any(weights[other] >= 0.5 for other in neighbors[index])
                    )
                    if jumps:
                        warnings.append(f"发现 {jumps} 条相邻权重突变边")
                    else:
                        passes.append("未发现超过阈值的相邻权重突变")
                    if isolated:
                        warnings.append(f"发现 {isolated} 个孤立的完全固定顶点")
                    else:
                        passes.append("未发现孤立的完全固定顶点")

            group_fields = (
                ("vertex_group_structural_stiffness", "结构刚度组"),
                ("vertex_group_shear_stiffness", "剪切刚度组"),
                ("vertex_group_bending", "弯曲刚度组"),
                ("vertex_group_shrink", "收缩组"),
            )
            for field, label in group_fields:
                name = getattr(settings, field, "")
                if not name:
                    continue
                group, values = _vertex_group_weights(obj, name)
                if group is None:
                    errors.append(f"{label}“{name}”不存在")
                elif not any(value > 1e-6 for value in values):
                    warnings.append(f"{label}“{name}”为空或全部权重为零")
                else:
                    passes.append(f"{label}“{name}”有效")

        props.weight_errors = len(errors)
        props.weight_warnings = len(warnings)
        def resolve_weight(issue):
            if "活动网格没有 Cloth" in issue:
                return "先运行“重新分析并应用”添加 Cloth，再创建并绑定固定组"
            if "固定部分" in issue and "没有设置固定组" in issue:
                return "编辑模式选择领口、夹子位置、发根或叶柄顶点，再点击“创建并绑定”"
            if "不存在" in issue:
                return "重新选择固定顶点并点击“创建并绑定”，以重建 Cloth 引用的顶点组"
            if "为空或全部权重为零" in issue:
                return "编辑模式选中需要固定的顶点，设置权重后点击“添加/更新所选”"
            if "固定功能没有启用" in issue:
                return "点击“创建并绑定”；插件会保留现有组并启用 Cloth 固定功能"
            if "权重突变" in issue:
                return "选择固定区边界，点击“平滑所选固定权重”2–5 次后重新检查"
            if "孤立的完全固定顶点" in issue:
                return "扩大该点周围的固定范围，或选中孤立点并点击“移除所选”"
            return None

        props.weight_report = _paired_issue_report(errors, warnings, passes, resolve_weight)
        level = 'WARNING' if errors or warnings else 'INFO'
        self.report({level}, f"权重检查完成：{len(errors)} 项必须处理，{len(warnings)} 项建议处理")
        return {'FINISHED'}


class CDA_OT_visualize_pin_weights(Operator):
    bl_idname = "cloth_distance.visualize_pin_weights"
    bl_label = "显示固定权重"
    bl_description = "把 Cloth 当前固定组写入临时颜色属性进行预览；蓝色为自由，红色为完全固定，不修改原权重"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT' and _find_cloth(obj) is not None

    def execute(self, context):
        obj = context.active_object
        pin_name = getattr(_find_cloth(obj).settings, "vertex_group_mass", "")
        group, weights = _vertex_group_weights(obj, pin_name)
        if not pin_name or group is None:
            self.report({'ERROR'}, "当前 Cloth 没有有效的固定组")
            return {'CANCELLED'}

        if not _ca_mesh_writable(self, obj, preview=True):
            return {'CANCELLED'}
        attribute = _start_color_preview(context, obj, "WEIGHTS")
        for index, item in enumerate(attribute.data):
            weight = weights[index]
            if weight < 0.25:
                t = weight * 4.0
                color = (0.0, t, 1.0, 1.0)
            elif weight < 0.5:
                t = (weight - 0.25) * 4.0
                color = (0.0, 1.0, 1.0 - t, 1.0)
            elif weight < 0.75:
                t = (weight - 0.5) * 4.0
                color = (t, 1.0, 0.0, 1.0)
            else:
                t = (weight - 0.75) * 4.0
                color = (1.0, 1.0 - t, 0.0, 1.0)
            item.color = color
        _activate_color_attribute_preview(context, obj, attribute)
        context.scene.cloth_distance_advisor.preview_active = "固定权重"
        self.report({'INFO'}, "已切换实体颜色预览：蓝=自由，红=完全固定")
        return {'FINISHED'}


class CDA_OT_visualize_density(Operator):
    bl_idname = "cloth_distance.visualize_density"
    bl_label = "显示网格密度"
    bl_description = "用红色表示过密、绿色表示适中、蓝色表示过疏"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        obj = context.active_object
        mesh = obj.data
        if len(mesh.vertices) < 2 or not mesh.edges:
            self.report({'ERROR'}, "网格需要至少两个顶点和一条边")
            return {'CANCELLED'}

        sums = [0.0] * len(mesh.vertices)
        counts = [0] * len(mesh.vertices)
        edge_lengths = []
        for edge in mesh.edges:
            a, b = edge.vertices
            length = (obj.matrix_world @ mesh.vertices[a].co - obj.matrix_world @ mesh.vertices[b].co).length
            if length <= 1e-12:
                continue
            edge_lengths.append(length)
            sums[a] += length
            sums[b] += length
            counts[a] += 1
            counts[b] += 1
        if not edge_lengths:
            self.report({'ERROR'}, "没有可用于密度分析的有效边")
            return {'CANCELLED'}

        edge_lengths.sort()
        low = _percentile(edge_lengths, 0.10)
        high = _percentile(edge_lengths, 0.90)
        span = max(high - low, 1e-12)
        if not _ca_mesh_writable(self, obj, preview=True):
            return {'CANCELLED'}
        attribute = _start_color_preview(context, obj, "DENSITY")

        for index, item in enumerate(attribute.data):
            average = sums[index] / counts[index] if counts[index] else high
            t = min(1.0, max(0.0, (average - low) / span))
            if t <= 0.5:
                color = (1.0 - 2.0 * t, 2.0 * t, 0.0, 1.0)
            else:
                color = (0.0, 2.0 - 2.0 * t, 2.0 * t - 1.0, 1.0)
            item.color = color

        _activate_color_attribute_preview(context, obj, attribute)
        context.scene.cloth_distance_advisor.preview_active = "网格密度"
        self.report({'INFO'}, "密度颜色已生成：红=过密，绿=适中，蓝=过疏")
        return {'FINISHED'}


class CDA_OT_clear_color_preview(Operator):
    bl_idname = "cloth_distance.clear_color_preview"
    bl_label = "关闭并清理颜色预览"
    bl_description = "仅移除活动网格上本插件创建的预览颜色，恢复先前视图。取消未确认的固定点预览，不删除顶点组"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'
                and _CA_PREVIEW in obj.data and obj.data.is_editable)

    def execute(self, context):
        mesh = context.active_object.data
        if not _end_color_preview(context, mesh):
            self.report({'WARNING'}, "当前网格没有本插件的颜色预览，请选中此前预览的物体")
            return {'CANCELLED'}
        context.scene.cloth_distance_advisor.preview_active = ""
        self.report({'INFO'}, "已清理当前物体的预览颜色")
        return {'FINISHED'}


def _mesh_components(obj):
    count = len(obj.data.vertices)
    neighbors = [set() for _ in range(count)]
    for edge in obj.data.edges:
        a, b = edge.vertices
        neighbors[a].add(b)
        neighbors[b].add(a)
    unseen = set(range(count))
    components = []
    while unseen:
        start = unseen.pop()
        component = {start}
        stack = [start]
        while stack:
            current = stack.pop()
            linked = neighbors[current] & unseen
            unseen.difference_update(linked)
            component.update(linked)
            stack.extend(linked)
        components.append(component)
    return components


def _component_diagonal(obj, indices):
    points = [obj.matrix_world @ obj.data.vertices[index].co for index in indices]
    if not points:
        return 0.0
    low = Vector((min(point.x for point in points), min(point.y for point in points), min(point.z for point in points)))
    high = Vector((max(point.x for point in points), max(point.y for point in points), max(point.z for point in points)))
    return (high - low).length


def _show_decoration_candidates(context, obj, candidate_indices):
    attribute = _start_color_preview(context, obj, "DECORATION")
    candidates = set(candidate_indices)
    for index, item in enumerate(attribute.data):
        item.color = (1.0, 0.12, 0.02, 1.0) if index in candidates else (0.03, 0.18, 0.55, 1.0)
    _activate_color_attribute_preview(context, obj, attribute)


def _bind_surface_deform(context, decoration, source):
    modifier = next((mod for mod in decoration.modifiers
                     if mod.type == 'SURFACE_DEFORM' and mod.target == source), None)
    if modifier is not None and modifier.is_bound:
        return True, modifier
    if not source.data.polygons or not decoration.data.vertices:
        return False, modifier
    created = modifier is None
    if modifier is None:
        modifier = decoration.modifiers.new(name="CA_SurfaceDeform", type='SURFACE_DEFORM')
        modifier.target = source
    context.view_layer.objects.active = decoration
    decoration.select_set(True)
    try:
        result = bpy.ops.object.surfacedeform_bind(modifier=modifier.name)
        if 'FINISHED' in result and modifier.is_bound:
            return True, modifier
    except RuntimeError:
        pass
    if created:
        decoration.modifiers.remove(modifier)
        modifier = None
    return False, modifier


def _separate_decoration_faces(context, source, face_indices, name_suffix):
    """Select real faces even when the user last worked in edge/face mode."""
    manual = source.mode == 'EDIT'
    if manual and len(context.objects_in_mode) != 1:
        raise RuntimeError("请单独编辑一件衣服后再分离装饰")
    if not manual:
        if not face_indices or len(face_indices) >= len(source.data.polygons):
            raise RuntimeError("候选为空或覆盖所有面，请重新扫描")
        bpy.ops.object.select_all(action='DESELECT')
        source.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
    before = set(context.scene.objects)
    try:
        bm = bmesh.from_edit_mesh(source.data)
        bm.faces.ensure_lookup_table()
        if not face_indices or len(face_indices) >= len(bm.faces):
            raise RuntimeError("请选中装饰对应的完整面，至少保留一个衣服主体面")
        if any(bm.faces[i].hide for i in face_indices):
            raise RuntimeError("候选中有隐藏面，请先显示并确认选择")
        bpy.ops.mesh.select_all(action='DESELECT')
        for index in face_indices:
            bm.faces[index].select_set(True)
        bmesh.update_edit_mesh(source.data, loop_triangles=False, destructive=False)
        result = bpy.ops.mesh.separate(type='SELECTED')
        if 'FINISHED' not in result:
            raise RuntimeError("Blender 未能分离所选装饰")
    except RuntimeError:
        if not manual and source.mode == 'EDIT':
            bpy.ops.object.mode_set(mode='OBJECT')
        raise
    if source.mode == 'EDIT':
        bpy.ops.object.mode_set(mode='OBJECT')
    created = [obj for obj in context.scene.objects if obj not in before and obj.type == 'MESH']
    if not created:
        raise RuntimeError("分离完成但未找到新装饰对象")
    decoration = max(created, key=lambda item: len(item.data.vertices))
    decoration.name = f"{source.name}_{name_suffix}"
    # Separate copies the source object's modifiers and custom properties.
    # The accessory follows the simulated garment and must not simulate again.
    for modifier in list(decoration.modifiers):
        if modifier.type in {'CLOTH', 'COLLISION'}:
            decoration.modifiers.remove(modifier)
    for key in (LAYER_KEY, ROLE_KEY, LAYER_AUTO_COLLISION_KEY, LAYER_COLLISION_PREV_USE_KEY,
                _LAYER_MANUAL, _LAYER_MANUAL_INDEX, _LAYER_MASK, _RELATION_NEXT, _RELATION_GAP,
                _RELATION_FRICTION, _RELATION_ORIGINAL, _RELATION_APPLIED, _RELATION_USE,
                PROXY_SOURCE_ID_KEY, SCALE_REFERENCE_KEY, SCALE_FACTOR_KEY, SCALE_MEASURE_VERSION_KEY):
        if key in decoration:
            del decoration[key]
    for item in (source, decoration):
        if "_ca_decoration_scan" in item:
            del item["_ca_decoration_scan"]
            group = item.vertex_groups.get(DECORATION_GROUP)
            if group and not group.lock_weight and _active_pin_group(item)[1] != group:
                item.vertex_groups.remove(group)
        _end_color_preview(context, item.data, restore_views=item == source)
    props = context.scene.cloth_distance_advisor
    props.decoration_component_count = props.decoration_vertex_count = 0
    props.preview_active = ""
    props.decoration_report = f"已从“{source.name}”分离 {len(decoration.data.polygons)} 个面，请检查衣服接缝"
    for obj in context.selected_objects:
        obj.select_set(False)
    decoration.select_set(True)
    context.view_layer.objects.active = decoration
    return decoration


def _decoration_scan_signature(obj, indices):
    from array import array
    return _ca_mesh_digest(obj, world=True) + hashlib.blake2b(
        array('i', sorted(indices)), digest_size=16).hexdigest()


def _decoration_group_safe(operator, obj):
    group = obj.vertex_groups.get(DECORATION_GROUP)
    rig = obj.find_armature()
    if rig and rig.data.bones.get(DECORATION_GROUP):
        operator.report({'WARNING'}, "装饰候选名称与骨骼同名，请手动选面分离")
        return False
    if group and (not obj.get("_ca_decoration_scan") or group.lock_weight
                  or _active_pin_group(obj)[1] == group):
        operator.report({'WARNING'}, "已有同名、锁定或正在使用的装饰组，请先重命名该组，再重新扫描")
        return False
    return True


class CDA_OT_scan_decorations(Operator):
    bl_idname = "cloth_distance.scan_decorations"
    bl_label = "扫描并预览独立装饰"
    bl_description = "扫描拓扑不相连的小型网格块，将候选写入临时顶点组并用红色预览；不会分离或删除几何"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _ca_mesh_writable(self, obj) or not _decoration_group_safe(self, obj):
            return {'CANCELLED'}
        components = _mesh_components(obj)
        props.decoration_component_count = 0
        props.decoration_vertex_count = 0
        if len(components) < 2:
            if _preview_attribute(obj.data, "DECORATION"):
                _end_color_preview(context, obj.data)
                props.preview_active = ""
            if obj.get("_ca_decoration_scan"):
                old = obj.vertex_groups.get(DECORATION_GROUP)
                if old:
                    obj.vertex_groups.remove(old)
                del obj["_ca_decoration_scan"]
            props.decoration_report = (
                "[警告] 网格只有一个连通主体，装饰可能已与衣服焊接。\n"
                "[建议] 进入编辑模式手动选择装饰面，再使用“分离所选面为装饰”。")
            self.report({'WARNING'}, "没有发现独立松散装饰；焊接装饰请手动选面")
            return {'FINISHED'}
        total = max(len(obj.data.vertices), 1)
        overall = max(_component_diagonal(obj, set(range(total))), 1e-8)
        face_vertices = {i for face in obj.data.polygons for i in face.vertices}
        components = [(component, _component_diagonal(obj, component))
                      for component in components if not component.isdisjoint(face_vertices)]
        # A densely tessellated button often has more vertices than the garment.
        main = max(components, key=lambda item: item[1])[0] if components else None
        candidates = []
        candidate_components = 0
        for component, diagonal in components:
            if component is main:
                continue
            size_ratio = diagonal / overall
            vertex_ratio = len(component) / total
            if (size_ratio <= props.decoration_size_ratio
                    or (vertex_ratio <= props.decoration_vertex_ratio
                        and size_ratio <= props.decoration_size_ratio * 2.0)):
                candidates.extend(component)
                candidate_components += 1
        group = obj.vertex_groups.get(DECORATION_GROUP)
        if group:
            group.remove(range(total))
        props.decoration_component_count = candidate_components
        props.decoration_vertex_count = len(candidates)
        if candidates:
            group = group or obj.vertex_groups.new(name=DECORATION_GROUP)
            group.add(candidates, 1.0, 'REPLACE')
            obj["_ca_decoration_scan"] = _decoration_scan_signature(obj, candidates)
            _show_decoration_candidates(context, obj, candidates)
            props.preview_active = "装饰候选"
            props.decoration_report = (
                f"[通过] 发现 {candidate_components} 个候选网格块，共 {len(candidates)} 个顶点。\n"
                "[预览] 已切换到实体顶点颜色：红色为候选装饰，蓝色为衣服主体。\n"
                "[建议] 旋转视图检查整圈区域，确认无衣片被误选后再分离。")
            self.report({'INFO'}, f"已显示红色预览：{candidate_components} 个独立装饰候选")
            return {'FINISHED'}
        if _preview_attribute(obj.data, "DECORATION"):
            _end_color_preview(context, obj.data)
            props.preview_active = ""
        props.decoration_report = (
            f"[警告] 找到 {len(components)} 个连通块，但没有符合当前尺寸阈值的装饰。\n"
            "[建议] 适当提高最大相对尺寸或最大顶点占比后重新扫描。")
        self.report({'WARNING'}, "没有符合当前阈值的装饰候选")
        return {'FINISHED'}


class CDA_OT_separate_decoration_candidates(Operator):
    bl_idname = "cloth_distance.separate_decoration_candidates"
    bl_label = "分离红色候选并绑定跟随"
    bl_description = "把扫描出的独立候选分离为一个装饰对象，并自动尝试用 Surface Deform 绑定到衣服主体"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'
                and obj.vertex_groups.get(DECORATION_GROUP) is not None
                and _preview_attribute(obj.data, "DECORATION") is not None)

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "分离红色装饰面？",
                               "候选面将从衣服分离。新装饰不继承布料与碰撞，改用表面形变跟随。")

    def execute(self, context):
        source = context.active_object
        if not _ca_mesh_writable(self, source, topology=True) or not _decoration_group_safe(self, source):
            return {'CANCELLED'}
        group, weights = _vertex_group_weights(source, DECORATION_GROUP)
        indices = {index for index, weight in enumerate(weights) if weight > 0.5}
        if source.get("_ca_decoration_scan") != _decoration_scan_signature(source, indices):
            self.report({'WARNING'}, "衣服、变换或候选组已经变化，请重新扫描装饰")
            return {'CANCELLED'}
        if not indices or len(indices) >= len(source.data.vertices):
            self.report({'ERROR'}, "候选为空或覆盖整个对象，请重新扫描并检查阈值")
            return {'CANCELLED'}
        try:
            faces = [face.index for face in source.data.polygons if indices.issuperset(face.vertices)]
            decoration = _separate_decoration_faces(context, source, faces, "Decorations")
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props = context.scene.cloth_distance_advisor
        props.decoration_source = source
        if len(decoration.data.polygons) != len(faces):
            self.report({'WARNING'}, "分离后的面数与候选不符，请撤销并检查网格")
            return {'FINISHED'}
        bound, _modifier = _bind_surface_deform(context, decoration, source)
        if bound:
            self.report({'INFO'}, f"已分离“{decoration.name}”并绑定 Surface Deform")
        else:
            self.report({'WARNING'}, "已分离，自动绑定失败。请检查网格和间距后点击“将当前装饰绑定到衣服”")
        return {'FINISHED'}


class CDA_OT_separate_selected_decoration(Operator):
    bl_idname = "cloth_distance.separate_selected_decoration"
    bl_label = "分离所选面为装饰"
    bl_description = "将当前衣服上选中的完整面分离为装饰并尝试绑定。若共用顶点，衣服可能留下孔洞，请及时检查"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == 'EDIT_MESH' and obj is not None and obj.type == 'MESH'

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "分离选中面？",
                               "所选面会从衣服移走，可能留下孔洞。新装饰不继承布料与碰撞。")

    def execute(self, context):
        source = context.active_object
        if not _ca_mesh_writable(self, source, topology=True):
            return {'CANCELLED'}
        bm = bmesh.from_edit_mesh(source.data)
        bm.faces.index_update()
        faces = [face.index for face in bm.faces if face.select and not face.hide]
        try:
            decoration = _separate_decoration_faces(context, source, faces, "SelectedDecoration")
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props = context.scene.cloth_distance_advisor
        props.decoration_source = source
        if len(decoration.data.polygons) != len(faces):
            self.report({'WARNING'}, "分离后的面数与选中面不符，请撤销并检查网格")
            return {'FINISHED'}
        bound, _modifier = _bind_surface_deform(context, decoration, source)
        if bound:
            self.report({'WARNING'}, "已分离并绑定；若原装饰与衣服共享顶点，请立即检查衣服是否留下孔洞")
        else:
            self.report({'WARNING'}, "已分离，自动绑定失败。请检查孔洞和间距，再点击“将当前装饰绑定到衣服”")
        return {'FINISHED'}


class CDA_OT_bind_decoration_surface(Operator):
    bl_idname = "cloth_distance.bind_decoration_surface"
    bl_label = "将当前装饰绑定到衣服"
    bl_description = "为活动装饰添加 Surface Deform，以“跟随衣服”字段中的对象为目标并执行 Bind"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        props = getattr(context.scene, "cloth_distance_advisor", None)
        return (obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'
                and props is not None and props.decoration_source is not None
                and props.decoration_source != obj)

    def execute(self, context):
        decoration = context.active_object
        source = context.scene.cloth_distance_advisor.decoration_source
        if _find_cloth(decoration) is not None:
            self.report({'WARNING'}, "当前装饰仍带有布料，请先处理装饰自身的布料，避免重复模拟")
            return {'CANCELLED'}
        bound, _modifier = _bind_surface_deform(context, decoration, source)
        if not bound:
            self.report({'ERROR'}, "绑定失败，请确认衣服表面有效、两个对象在初始帧且装饰靠近衣服")
            return {'CANCELLED'}
        self.report({'INFO'}, f"“{decoration.name}”已通过 Surface Deform 跟随“{source.name}”")
        return {'FINISHED'}


def _test_winds(scene, source):
    return [obj for obj in scene.objects if obj.get(WIND_KEY, False) and obj.type == 'EMPTY'
            and ((obj.get("ca_wind_owner") == source) if "ca_wind_owner" in obj
                 else obj.get(WIND_SOURCE_KEY, "") == source.name)]


class CDA_OT_add_test_wind(Operator):
    bl_idname = "cloth_distance.add_test_wind"
    bl_label = "添加/更新测试风力"
    bl_description = "在活动布料旁添加或更新场景风，其他布料也可能受影响。回到开始帧播放，测试后可移除"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        source = context.active_object
        cloth = _find_cloth(source)
        if cloth is None:
            self.report({'ERROR'}, "活动网格没有 Cloth 修改器，请先添加布料")
            return {'CANCELLED'}
        if not _can_edit_cloth(self, source):
            return {'CANCELLED'}

        props = context.scene.cloth_distance_advisor
        directions = {
            'X_POS': Vector((1.0, 0.0, 0.0)),
            'X_NEG': Vector((-1.0, 0.0, 0.0)),
            'Y_POS': Vector((0.0, 1.0, 0.0)),
            'Y_NEG': Vector((0.0, -1.0, 0.0)),
        }
        direction = directions[props.wind_direction]
        corners = [source.matrix_world @ Vector(corner) for corner in source.bound_box]
        center = sum(corners, Vector()) / len(corners)
        size = max((max(point[i] for point in corners) - min(point[i] for point in corners)
                    for i in range(3)), default=1.0)
        size = max(size, 0.001)

        winds = _test_winds(context.scene, source)
        wind = winds[0] if winds else None
        if wind is None:
            selected = list(context.selected_objects)
            bpy.ops.object.effector_add(type='WIND', location=center)
            wind = context.active_object
            wind.name = f"CA_TestWind_{source.name}"
            wind[WIND_KEY] = True
            wind[WIND_SOURCE_KEY] = source.name
            wind.select_set(False)
            for item in selected:
                item.select_set(True)
            context.view_layer.objects.active = source

        wind["ca_wind_owner"] = source
        wind[WIND_SOURCE_KEY] = source.name
        wind.location = center - direction * size * 1.25
        wind.rotation_euler = direction.to_track_quat('Z', 'Y').to_euler()
        wind.empty_display_type = 'SINGLE_ARROW'
        wind.empty_display_size = size * 0.35
        wind.field.type = 'WIND'
        wind.field.strength = props.wind_strength
        wind.field.noise = props.wind_noise
        wind.field.flow = props.wind_flow
        try:
            wind.field.shape = 'PLANE'
        except (AttributeError, TypeError):
            pass

        self.report({'INFO'}, "测试风已就位。回到开始帧播放，其他布料也可能受风影响")
        return {'FINISHED'}


class CDA_OT_remove_test_wind(Operator):
    bl_idname = "cloth_distance.remove_test_wind"
    bl_label = "删除测试风力"
    bl_description = "删除为活动布料创建的测试 Wind 力场，不影响其他力场或布料设置"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'OBJECT'

    def execute(self, context):
        winds = _test_winds(context.scene, context.active_object)
        if any(not wind.is_editable or len(wind.users_scene) > 1 for wind in winds):
            self.report({'WARNING'}, "测试风正在多个场景共用或只读，请先检查其场景归属")
            return {'CANCELLED'}
        for wind in winds:
            bpy.data.objects.remove(wind, do_unlink=True)
        if not winds:
            self.report({'INFO'}, "活动布料没有由本插件创建的测试风力")
        else:
            self.report({'INFO'}, f"已删除 {len(winds)} 个测试风力")
        return {'FINISHED'}


def _cache_context(context, obj, cache):
    return context.temp_override(
        scene=context.scene,
        object=obj,
        active_object=obj,
        point_cache=cache,
    )


def _disk_cache_path():
    folder, name = os.path.split(bpy.data.filepath)
    return os.path.join(folder, "blendcache_" + os.path.splitext(name)[0])


def _draw_disk_cache(layout, props):
    if not bpy.data.filepath:
        layout.label(text="磁盘缓存需要先保存工程", icon='ERROR')
    else:
        layout.label(text="保存到工程旁的文件夹", icon='FILE_FOLDER')
        layout.label(text=os.path.basename(_disk_cache_path()))
    if 'compression' in bpy.types.PointCache.bl_rna.properties:
        layout.prop(props, "cache_compression")


def _validate_cache_storage(props, cache):
    if cache.use_external:
        return False, "正在读取外部缓存。请先在布料缓存面板断开外部缓存"
    if cache.is_baking:
        return False, "当前缓存正在烘焙，请稍后再试"
    if props.cache_storage != 'DISK':
        return True, "内存/项目缓存"
    if not bpy.data.filepath:
        return False, "使用磁盘缓存前，请先保存当前 .blend 文件"
    directory = _disk_cache_path()
    target = directory if os.path.exists(directory) else os.path.dirname(directory)
    if not os.path.isdir(target) or not os.access(target, os.W_OK):
        return False, f"工程旁无法写入磁盘缓存，请另存工程或选择内存缓存：{directory}"
    return True, directory


def _cache_snapshot(cache):
    return {key: getattr(cache, key) for key in (
        "frame_start", "frame_end", "use_disk_cache", "use_library_path", "compression")
        if hasattr(cache, key)}


def _configure_cache_storage(props, cache):
    ok, storage = _validate_cache_storage(props, cache)
    if not ok:
        return False, storage
    if cache.is_baked:
        return False, "请先清除现有烘焙"
    disk = props.cache_storage == 'DISK'
    previous = _cache_snapshot(cache)
    try:
        if disk:
            # PointCache.filepath only affects external caches. Blender names local bakes.
            if hasattr(cache, 'compression'):
                cache.compression = props.cache_compression
            cache.use_library_path = False
        cache.use_disk_cache = disk
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        for key, value in previous.items():
            if getattr(cache, key) != value:
                setattr(cache, key, value)
        return False, f"无法设置缓存：{exc}"
    return True, storage


def _layer_managed(obj):
    return obj is not None and (obj.get(LAYER_KEY, 0) > 0 or _layer_filter(obj) is not None)


def _protect_layer_colliders(operator, scene, targets):
    targets = set(targets)
    if not targets:
        return False
    for garment in _layer_objects(scene):
        if not _layer_managed(garment) or not _cloth_locked(garment):
            continue
        mask = _layer_filter(garment)
        if garment in targets or (mask and not targets.isdisjoint(mask.all_objects)):
            operator.report({'WARNING'}, f"{garment.name} 的分层缓存依赖此碰撞，{_LAYER_GUIDE}先清除分层烘焙")
            return True
    return False


def _allow_single_cache(operator, context):
    obj = context.active_object
    if _layer_managed(obj):
        operator.report({'WARNING'}, f"{obj.name} 是分层衣物，{_LAYER_GUIDE}操作，避免上下层缓存不同步")
        return False
    if context.mode != 'OBJECT' or not obj.is_editable:
        operator.report({'WARNING'}, "请在物体模式下选择可编辑的本地布料")
        return False
    return True


class CDA_OT_set_test_range(Operator):
    bl_idname = "cloth_distance.set_test_range"
    bl_label = "设置测试范围"
    bl_description = "将活动布料缓存的起止帧设为下面的测试范围"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and _find_cloth(context.active_object) is not None

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        if not _allow_single_cache(self, context):
            return {'CANCELLED'}
        if props.test_frame_end < props.test_frame_start:
            self.report({'ERROR'}, "结束帧不能早于开始帧")
            return {'CANCELLED'}
        cache = _find_cloth(context.active_object).point_cache
        if cache.is_baked:
            self.report({'ERROR'}, "请先清除现有烘焙，再修改帧范围")
            return {'CANCELLED'}
        configured, storage = _configure_cache_storage(props, cache)
        if not configured:
            self.report({'ERROR'}, storage)
            return {'CANCELLED'}
        cache.frame_start = props.test_frame_start
        cache.frame_end = props.test_frame_end
        self.report({'INFO'}, f"缓存范围已设为 {cache.frame_start}–{cache.frame_end}；{storage}")
        return {'FINISHED'}


class CDA_OT_bake(Operator):
    bl_idname = "cloth_distance.bake"
    bl_label = "烘焙活动布料"
    bl_description = ("选择带 Cloth 的模拟对象，按当前帧范围烘焙模拟\n"
                      "需要改参数时先清除旧烘焙，再重新烘焙")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and _find_cloth(context.active_object) is not None

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        if not _allow_single_cache(self, context):
            return {'CANCELLED'}
        cache = _find_cloth(obj).point_cache
        if cache.is_baked:
            self.report({'WARNING'}, f"已烘焙 {cache.frame_start}–{cache.frame_end} 帧。修改范围前先清除烘焙")
            return {'CANCELLED'}
        if not _find_cloth(obj).show_viewport:
            self.report({'WARNING'}, "先打开布料修改器的视图显示，再烘焙")
            return {'CANCELLED'}
        previous = _cache_snapshot(cache)
        if props.test_frame_end < props.test_frame_start:
            self.report({'ERROR'}, "结束帧不能早于开始帧")
            return {'CANCELLED'}
        configured, storage = _configure_cache_storage(props, cache)
        if not configured:
            self.report({'ERROR'}, storage)
            return {'CANCELLED'}
        cache.frame_start = props.test_frame_start
        cache.frame_end = props.test_frame_end
        frame, subframe = context.scene.frame_current, context.scene.frame_subframe
        try:
            context.scene.frame_set(cache.frame_start)
            with _cache_context(context, obj, cache):
                result = bpy.ops.ptcache.bake(bake=True)
            if 'FINISHED' not in result or not cache.is_baked:
                raise RuntimeError("烘焙未完成，请检查缓存设置")
        except (RuntimeError, ValueError, TypeError) as exc:
            problems = _rollback_layer_bake(context, [(obj, previous)], [], [])
            detail = "，请检查缓存状态和范围" if problems else ""
            self.report({'ERROR'}, f"无法烘焙：{exc}{detail}")
            return {'CANCELLED'}
        finally:
            context.scene.frame_set(frame, subframe=subframe)
        self.report({'INFO'}, f"{obj.name} 已烘焙 {cache.frame_start}–{cache.frame_end} 帧，{storage}")
        return {'FINISHED'}


class CDA_OT_clear_bake(Operator):
    bl_idname = "cloth_distance.clear_bake"
    bl_label = "一键清除烘焙"
    bl_description = "选择带 Cloth 的布料并清除其烘焙缓存；修改参数或重新测试前使用"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        obj = context.active_object
        if not _allow_single_cache(self, context):
            return {'CANCELLED'}
        cache = _find_cloth(obj).point_cache
        if not cache.is_baked or cache.use_external:
            return self.execute(context)
        return _confirm_change(self, context, event, "清除活动布料缓存？",
                               f"只清除 {obj.name} 的 {cache.frame_start}–{cache.frame_end} 帧缓存，需要重新烘焙。")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and _find_cloth(context.active_object) is not None

    def execute(self, context):
        obj = context.active_object
        if not _allow_single_cache(self, context):
            return {'CANCELLED'}
        cache = _find_cloth(obj).point_cache
        if cache.use_external or cache.is_baking:
            self.report({'ERROR'}, "正在烘焙或使用外部缓存，请先停止或断开外部缓存")
            return {'CANCELLED'}
        if not cache.is_baked:
            self.report({'INFO'}, "当前布料没有已烘焙缓存")
            return {'CANCELLED'}
        try:
            with _cache_context(context, obj, cache):
                result = bpy.ops.ptcache.free_bake()
        except RuntimeError as exc:
            self.report({'ERROR'}, f"无法清除烘焙：{exc}")
            return {'CANCELLED'}
        if 'FINISHED' not in result or cache.is_baked:
            self.report({'ERROR'}, "清除烘焙未完成")
            return {'CANCELLED'}
        self.report({'INFO'}, "已清除活动布料的烘焙缓存")
        return {'FINISHED'}


def _selected_mesh_objects(context):
    return [obj for obj in context.selected_objects if obj.type == 'MESH' and obj.library is None]


def _collider_signature(objects, preset):
    return repr((preset, sorted((obj.name_full, _ca_mesh_digest(obj, world=True)) for obj in objects)))


class CDA_OT_analyze_colliders(Operator):
    bl_idname = "cloth_distance.analyze_colliders"
    bl_label = "分析选中碰撞体"
    bl_description = "只读分析所选网格的世界空间边长，按用途推荐 Collision 参数，核对后再批量应用"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        objects = _selected_mesh_objects(context)
        lengths = []
        for obj in objects:
            mesh = obj.data
            world = obj.matrix_world
            for edge in mesh.edges:
                a, b = edge.vertices
                length = (world @ mesh.vertices[a].co - world @ mesh.vertices[b].co).length
                if length > 1e-12:
                    lengths.append(length)
        if not lengths:
            self.report({'ERROR'}, "所选网格没有可分析的有效边")
            return {'CANCELLED'}

        lengths.sort()
        basis = _percentile(lengths, 0.10)
        factors = {
            'CHARACTER': (0.12, 0.06, 5.0, 0.50, False, True),
            'GROUND': (0.18, 0.10, 15.0, 0.80, False, True),
            'FAST': (0.30, 0.15, 5.0, 0.70, False, True),
        }
        outer, inner, friction, damping, culling, normal = factors[props.collider_preset]
        props.collider_basis = basis
        props.collider_count = len(objects)
        props.collider_signature = _collider_signature(objects, props.collider_preset)
        props.collider_outer = min(1.0, max(0.001, basis * outer))
        props.collider_inner = min(1.0, max(0.001, basis * inner))
        props.collider_friction = friction
        props.collider_damping = damping
        props.collider_use_culling = culling
        props.collider_use_normal = normal
        preset_advice = {
            'CHARACTER': "角色碰撞体宜使用平滑低模代理；手指、饰品等细节可从碰撞代理中移除",
            'GROUND': "静态表面可使用较高摩擦；若布料难以滑动或堆叠发抖，请降低摩擦",
            'FAST': "快速运动除增大厚度外，还应提高 Cloth Quality 与 Collision Quality",
        }
        props.collider_advice = "\n".join((
            "[建议] " + preset_advice[props.collider_preset],
            "[建议] 应用后清除旧布料缓存，先烘焙 20–50 帧检查穿模和悬空",
            "[建议] 如果布料悬空，同时降低碰撞体外部厚度和布料物体碰撞距离",
        ))
        self.report({'INFO'}, f"已分析 {len(objects)} 个碰撞网格，可检查并应用建议")
        return {'FINISHED'}


class CDA_OT_apply_colliders(Operator):
    bl_idname = "cloth_distance.apply_colliders"
    bl_label = "批量应用到选中碰撞体"
    bl_description = "为所有选中网格添加或更新 Collision，并写入上方建议参数；修改后需要重新烘焙布料"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        objects = _selected_mesh_objects(context)
        if props.collider_count < 1:
            self.report({'ERROR'}, "请先分析选中的碰撞体")
            return {'CANCELLED'}
        if props.collider_signature != _collider_signature(objects, props.collider_preset):
            self.report({'ERROR'}, "碰撞体选择、用途或网格已变化，请重新分析所选碰撞体")
            return {'CANCELLED'}
        if _protect_layer_colliders(self, context.scene, objects):
            return {'CANCELLED'}
        for obj in objects:
            cloth = _find_cloth(obj)
            if not obj.is_editable or (cloth and (cloth.point_cache.is_baking or cloth.point_cache.use_external)):
                self.report({'ERROR'}, f"{obj.name} 只读、烘焙中或使用外部缓存，请取消选择此对象")
                return {'CANCELLED'}
            if _layer_managed(obj):
                self.report({'WARNING'}, f"分层衣服由插件自动设置碰撞，{_LAYER_GUIDE}逐层烘焙")
                return {'CANCELLED'}
        applied = 0
        for obj in objects:
            modifier = next((mod for mod in obj.modifiers if mod.type == 'COLLISION'), None)
            if modifier is None:
                modifier = obj.modifiers.new(name="Collision", type='COLLISION')
            # An explicit application takes ownership from the temporary layer setup.
            for key in (LAYER_AUTO_COLLISION_KEY, LAYER_COLLISION_PREV_USE_KEY, _LAYER_MANUAL, _LAYER_MANUAL_INDEX):
                if key in obj:
                    del obj[key]
            settings = obj.collision
            settings.use = True
            settings.thickness_outer = props.collider_outer
            settings.thickness_inner = props.collider_inner
            settings.cloth_friction = props.collider_friction
            settings.damping = props.collider_damping
            settings.use_culling = props.collider_use_culling
            settings.use_normal = props.collider_use_normal
            applied += 1
        self.report({'INFO'}, f"已更新 {applied} 个碰撞体；请清除并重新烘焙相关布料")
        return {'FINISHED'}


class CDA_OT_fast_character_collision(Operator):
    bl_idname = "cloth_distance.fast_character_collision"
    bl_label = "设置所选碰撞体"
    bl_description = ("选择需要阻挡模拟对象的网格并添加或更新 Collision；穿戴/毛发使用角色预设，"
                      "自由物体/自然薄片使用静态物体预设；这里主动添加的碰撞体不会被分层清理删除")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        if any(_find_cloth(item) for item in _selected_mesh_objects(context)):
            self.report({'WARNING'}, "当前选择包含布料。请只选身体或静态碰撞体，再点设置碰撞")
            return {'CANCELLED'}
        character = props.simulation_purpose in {'WEARABLE', 'HAIR_RIBBON'}
        props.collider_preset = 'CHARACTER' if character else 'GROUND'
        analyzed = bpy.ops.cloth_distance.analyze_colliders()
        if 'FINISHED' not in analyzed:
            return {'CANCELLED'}
        applied = bpy.ops.cloth_distance.apply_colliders()
        if 'FINISHED' not in applied:
            return {'CANCELLED'}
        label = "角色/人体" if character else "地面/静态物体"
        self.report({'INFO'}, f"已按{label}预设设置选中的碰撞体")
        return {'FINISHED'}


class CDA_OT_remove_selected_cloth_collision(Operator):
    bl_idname = "cloth_distance.remove_selected_cloth_collision"
    bl_label = "移除所选布料碰撞"
    bl_description = "删除选中且带 Cloth 的衣物对象上的 Collision；不会处理身体、地面等没有 Cloth 的碰撞体"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(
            obj.type == 'MESH' and _find_cloth(obj) is not None and _find_collision(obj) is not None
            for obj in context.selected_objects)

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "移除所选衣服的碰撞？",
                               "移除同时含布料和碰撞的所选衣物上的碰撞修改器，可能需要重烤外层。")

    def execute(self, context):
        candidates = [obj for obj in context.selected_objects if obj.type == 'MESH'
                      and obj.get(LAYER_KEY) != 0 and _find_cloth(obj) and _find_collision(obj)]
        if _protect_layer_colliders(self, context.scene, candidates):
            return {'CANCELLED'}
        if any(_cloth_locked(obj) for obj in candidates):
            self.report({'WARNING'}, "所选布料有烘焙或外部缓存，请先停止烘焙并清除或断开缓存")
            return {'CANCELLED'}
        removed_objects = []
        for obj in context.selected_objects:
            if obj.type != 'MESH' or obj.get(LAYER_KEY) == 0 or not obj.is_editable:
                continue
            cloth = _find_cloth(obj)
            if cloth is None:
                continue
            collisions = [modifier for modifier in obj.modifiers if modifier.type == 'COLLISION']
            if not collisions:
                continue
            for modifier in collisions:
                obj.modifiers.remove(modifier)
            for key in (LAYER_AUTO_COLLISION_KEY, LAYER_COLLISION_PREV_USE_KEY, _LAYER_MANUAL, _LAYER_MANUAL_INDEX):
                if key in obj:
                    del obj[key]
            removed_objects.append(obj.name)

        if not removed_objects:
            self.report({'WARNING'}, "选中对象中没有同时带 Cloth 和 Collision 的衣物")
            return {'CANCELLED'}
        self.report({'INFO'}, "已移除所选布料的碰撞：" + "、".join(removed_objects))
        return {'FINISHED'}


def _proxy_source_id(source):
    source_id = source.get(PROXY_SOURCE_ID_KEY, "")
    # Shift+D copies ID properties. Object references still point at the real owner.
    if not source_id or any(
            other != source and not other.get(PROXY_KEY) and other.get(PROXY_SOURCE_ID_KEY) == source_id
            for other in bpy.data.objects):
        source_id = uuid.uuid4().hex
        source[PROXY_SOURCE_ID_KEY] = source_id
    return source_id


def _collision_proxies(scene, source):
    if source.get(PROXY_KEY):
        return []
    proxies = []
    for obj in scene.objects:
        if not obj.get(PROXY_KEY, False) or obj == source or obj.library:
            continue
        follow = next((m for m in obj.modifiers if m.type == 'SURFACE_DEFORM'), None)
        if follow and follow.target and follow.target != source:
            continue
        if obj.parent == source or (not obj.parent and follow and follow.target == source):
            proxies.append(obj)
    return proxies


def _proxy_source_poll(context):
    obj = context.active_object
    return bool(obj and obj.type == 'MESH' and obj.mode == 'OBJECT' and obj.is_editable
                and not obj.get(PROXY_KEY))


def _remove_proxy_object(proxy):
    mesh = proxy.data
    bpy.data.objects.remove(proxy, do_unlink=True)
    if mesh and not mesh.users and not mesh.library:
        bpy.data.meshes.remove(mesh)


class CDA_OT_create_collision_proxy(Operator):
    bl_idname = "cloth_distance.create_collision_proxy"
    bl_label = "一键生成代理碰撞体"
    bl_description = "从活动网格当前外形生成独立的封闭低模碰撞壳；不会修改原模型、骨骼权重或形态键"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _proxy_source_poll(context)

    def invoke(self, context, event):
        if _collision_proxies(context.scene, context.active_object):
            return _confirm_change(self, context, event, "替换此网格的代理？", "绑定成功后替换旧代理，请重新烘焙相关布料")
        return self.execute(context)

    def execute(self, context):
        source = context.active_object
        props = context.scene.cloth_distance_advisor
        corners = [source.matrix_world @ Vector(corner) for corner in source.bound_box]
        size = max((max(point[i] for point in corners) - min(point[i] for point in corners)
                    for i in range(3)), default=0.0)
        if size <= 1e-8:
            self.report({'ERROR'}, "活动网格尺寸为零，无法生成代理碰撞体")
            return {'CANCELLED'}

        old_proxies = list(_collision_proxies(context.scene, source))
        if _protect_layer_colliders(self, context.scene, old_proxies):
            return {'CANCELLED'}
        if any(len(item.users_scene) > 1 or item.get(LAYER_KEY, -1) > 0 for item in old_proxies):
            self.report({'ERROR'}, "旧代理由多个场景共享或已作为服装层，请先解除共享或移除服装层标记")
            return {'CANCELLED'}

        depsgraph = context.evaluated_depsgraph_get()
        evaluated = source.evaluated_get(depsgraph)
        mesh = bpy.data.meshes.new_from_object(evaluated, depsgraph=depsgraph)
        mesh.transform(source.matrix_world)
        proxy = bpy.data.objects.new(f"CA_CollisionProxy_{source.name}", mesh)
        context.collection.objects.link(proxy)
        proxy[PROXY_KEY] = True
        proxy[PROXY_SOURCE_KEY] = source.name
        proxy[PROXY_SOURCE_ID_KEY] = _proxy_source_id(source)
        proxy.hide_render = True
        proxy.display_type = 'WIRE'

        selected = list(context.selected_objects)
        for item in selected:
            item.select_set(False)
        proxy.select_set(True)
        context.view_layer.objects.active = proxy
        remesh = proxy.modifiers.new(name="CA_VoxelSeal", type='REMESH')
        remesh.mode = 'VOXEL'
        remesh.voxel_size = size / props.proxy_resolution
        remesh.use_smooth_shade = True
        try:
            result = bpy.ops.object.modifier_apply(modifier=remesh.name)
            if 'FINISHED' not in result:
                raise RuntimeError("体素重构未完成")
        except RuntimeError as exc:
            _remove_proxy_object(proxy)
            for item in selected:
                item.select_set(True)
            context.view_layer.objects.active = source
            self.report({'ERROR'}, f"代理重构失败：{exc}")
            return {'CANCELLED'}

        if not proxy.data.vertices:
            _remove_proxy_object(proxy)
            for item in selected:
                item.select_set(True)
            context.view_layer.objects.active = source
            self.report({'ERROR'}, "源网格过于开放，未能形成代理表面；请先封闭主要缺口")
            return {'CANCELLED'}

        proxy.data.update()
        if props.proxy_offset > 0.0:
            for vertex in proxy.data.vertices:
                vertex.co += vertex.normal * props.proxy_offset
            proxy.data.update()
        for polygon in proxy.data.polygons:
            polygon.use_smooth = True

        # Parent preserves whole-object transforms; Surface Deform below handles
        # armature, shape-key and other evaluated mesh deformation.
        proxy.parent = source
        proxy.matrix_parent_inverse = source.matrix_world.inverted_safe()

        follow = proxy.modifiers.new(name="CA Follow Source", type='SURFACE_DEFORM')
        follow.target = source
        try:
            result = bpy.ops.object.surfacedeform_bind(modifier=follow.name)
        except RuntimeError as exc:
            result = {'CANCELLED'}
            bind_error = str(exc)
        else:
            bind_error = "绑定操作未完成"
        if 'FINISHED' not in result or not follow.is_bound:
            _remove_proxy_object(proxy)
            for item in selected:
                item.select_set(True)
            context.view_layer.objects.active = source
            props.proxy_status = "生成失败：代理无法绑定并跟随原对象；旧代理已保留"
            self.report({'ERROR'}, f"代理跟随绑定失败：{bind_error}；旧代理已保留")
            return {'CANCELLED'}
        proxy[PROXY_FOLLOW_KEY] = True

        _ensure_collision(proxy)
        settings = proxy.collision
        settings.use = True
        settings.thickness_outer = props.collider_outer
        settings.thickness_inner = props.collider_inner
        settings.cloth_friction = props.collider_friction
        settings.damping = props.collider_damping
        settings.use_culling = props.collider_use_culling
        settings.use_normal = props.collider_use_normal

        # Only replace the previous proxy after the new mesh and follow binding succeed.
        selected = [item for item in selected if item not in old_proxies]
        for old in old_proxies:
            if old != proxy:
                if old.get(LAYER_KEY) == 0:
                    proxy[LAYER_KEY] = 0
                    proxy[ROLE_KEY] = 'BODY'
                for collection in old.users_collection:
                    if not collection.library and proxy.name not in collection.objects:
                        collection.objects.link(proxy)
                _remove_proxy_object(old)
        proxy.name = f"CA_CollisionProxy_{source.name}"

        proxy.select_set(False)
        for item in selected:
            item.select_set(True)
        context.view_layer.objects.active = source
        props.proxy_status = f"已绑定：{proxy.name} 会跟随 {source.name} 的骨骼与形变"
        self.report({'INFO'}, f"已生成并绑定代理碰撞体 {proxy.name}；会跟随原对象动画")
        return {'FINISHED'}


class CDA_OT_delete_collision_proxy(Operator):
    bl_idname = "cloth_distance.delete_collision_proxy"
    bl_label = "删除代理"
    bl_description = "删除由本插件为活动网格生成的代理碰撞体，不修改原模型"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _proxy_source_poll(context)

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "删除此网格的代理？", "将删除此网格绑定的碰撞代理，请重新检查服装层级")

    def execute(self, context):
        proxies = _collision_proxies(context.scene, context.active_object)
        if _protect_layer_colliders(self, context.scene, proxies):
            return {'CANCELLED'}
        if any(len(item.users_scene) > 1 or item.get(LAYER_KEY, -1) > 0 for item in proxies):
            self.report({'ERROR'}, "代理由多个场景共享或已作为服装层，请先解除共享或移除服装层标记")
            return {'CANCELLED'}
        for proxy in proxies:
            _remove_proxy_object(proxy)
        context.scene.cloth_distance_advisor.proxy_status = (
            f"已删除 {len(proxies)} 个代理碰撞体" if proxies else "当前对象没有插件生成的代理")
        self.report({'INFO'}, f"已删除 {len(proxies)} 个代理碰撞体" if proxies else "当前对象没有插件生成的代理")
        return {'FINISHED'}


def _relation_objects(props):
    if props.garment_relation == 'A_OUTSIDE':
        return props.garment_b, props.garment_a
    return props.garment_a, props.garment_b


def _multilayer_flow_lines(scene):
    """Build the exact automatic bake/collision route using current object names."""
    lines = []
    step = 1
    objects = _layer_objects(scene)
    for obj in objects:
        role = obj.get(ROLE_KEY, '')
        layer = int(obj.get(LAYER_KEY, -1))
        label = LAYER_NAMES.get(role, (layer, f"第 {layer} 层", True))[1]
        if layer == 0:
            collider = _find_collision(obj)
            state = ("碰撞已就绪" if collider and collider.show_viewport and obj.collision.use
                     else "请启用碰撞或重新加入身体层")
            lines.append(f"{step}. {label}：{obj.name} — {state}")
            step += 1
            continue
        cloth = _find_cloth(obj)
        baked = bool(cloth and cloth.point_cache.is_baked)
        lines.append(f"{step}. {label}：{obj.name} — "
                     + ("检查已有缓存后复用" if baked else "烘焙布料"))
        step += 1
        if obj != objects[-1]:
            collision = _find_collision(obj)
            lines.append(f"{step}. {obj.name} — "
                         + ("复用碰撞，供后续衣物使用" if collision else "自动添加临时碰撞"))
            step += 1
    return lines


class CDA_OT_show_garment_relation_steps(Operator):
    bl_idname = "cloth_distance.show_garment_relation_steps"
    bl_label = "衣层关系操作步骤"
    bl_description = "查看两件衣服内外关系、分析、应用和下摆应急排除的操作顺序"
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=520)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        inner, outer = _relation_objects(props)
        layout.label(text="适用于两件衣服互相覆盖，例如长上衣下摆盖住裙子", icon='INFO')
        layout.label(text="1. 同时选择两件衣服，最后选择的活动对象作为衣服 A")
        layout.label(text="2. 获取 A/B，并选择 A 在外或 B 在外")
        layout.label(text="3. 分析初始交叉、网格密度和建议层间距")
        layout.label(text="4. 应用关系后到多层服装面板逐层烘焙，烤完内层才加临时碰撞")
        layout.label(text="5. 短范围测试；普通情况不要使用下摆排除")
        box = layout.box()
        box.label(text="当前选择", icon='OUTLINER_COLLECTION')
        if inner and outer and inner != outer:
            box.label(text=f"内层：{inner.name}  →  外层：{outer.name}")
        else:
            box.label(text="尚未指定两件不同的衣服")
        warning = layout.box()
        warning.alert = True
        warning.label(text="下摆排除是应急功能：选中区域可能穿过身体和其他衣服", icon='ERROR')

    def execute(self, _context):
        return {'FINISHED'}


class CDA_OT_show_multilayer_steps(Operator):
    bl_idname = "cloth_distance.show_multilayer_steps"
    bl_label = "多层服装操作步骤"
    bl_description = "查看层级设置、检查和自动从内到外烘焙的完整顺序"
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=560)

    def draw(self, context):
        layout = self.layout
        layout.label(text="1. 身体加入第 0 层；衣服按内层、中层、外层、大袖加入", icon='INFO')
        layout.label(text="2. 点击检查，先处理初始交叉、缩放和修改器问题")
        layout.label(text="3. 设置测试帧范围，点击从内到外逐层烘焙")
        layout.label(text="4. 前层烘焙后自动供后续衣物碰撞，末件不加临时碰撞")
        layout.label(text="5. 修改网格、层级或参数前，先清除全部分层烘焙")
        flow = layout.box()
        flow.label(text="当前自动烘焙路线", icon='SORTTIME')
        lines = _multilayer_flow_lines(context.scene)
        if lines:
            for line in lines:
                flow.label(text=line)
        else:
            flow.label(text="尚未加入身体或衣服对象")

    def execute(self, _context):
        return {'FINISHED'}


class CDA_OT_capture_garments(Operator):
    bl_idname = "cloth_distance.capture_garments"
    bl_label = "从选择获取 A/B"
    bl_description = "把活动网格设为衣服 A，并把另一个选中网格设为衣服 B"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and len([obj for obj in context.selected_objects if obj.type == 'MESH']) >= 2

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        active = context.active_object
        others = [obj for obj in context.selected_objects if obj.type == 'MESH' and obj != active]
        if active is None or active.type != 'MESH' or not active.select_get() or len(others) != 1:
            self.report({'WARNING'}, "请只选两件衣服，最后选择的网格为 A")
            return {'CANCELLED'}
        props.garment_a = active
        props.garment_b = others[0]
        self.report({'INFO'}, f"衣服 A：{active.name}；衣服 B：{others[0].name}")
        return {'FINISHED'}


class CDA_OT_analyze_garment_relation(Operator):
    bl_idname = "cloth_distance.analyze_garment_relation"
    bl_label = "分析衣层关系"
    bl_description = "只读检查两件衣服的初始交叉和网格密度，推荐总间距，检查后再应用衣层关系"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        props = context.scene.cloth_distance_advisor
        return props.garment_a is not None and props.garment_b is not None

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        if props.garment_a == props.garment_b:
            self.report({'ERROR'}, "衣服 A 和衣服 B 不能是同一个物体")
            return {'CANCELLED'}
        inner, outer = _relation_objects(props)
        inner_p10 = _object_edge_p10(inner)
        outer_p10 = _object_edge_p10(outer)
        valid = [value for value in (inner_p10, outer_p10) if value > 0.0]
        if not valid:
            self.report({'ERROR'}, "两件衣服没有可分析的有效网格边")
            return {'CANCELLED'}
        basis = min(valid)
        props.garment_gap = min(1.0, max(0.002, basis * 0.20))
        props["_ca_suggested_gap"] = True
        lines = [
            f"[顺序] 内层：{inner.name} → 外层：{outer.name}",
            f"[密度] 内层第10百分位：{_display_length(context.scene, inner_p10)}",
            f"[密度] 外层第10百分位：{_display_length(context.scene, outer_p10)}",
            f"[建议] 总层间间距：{_display_length(context.scene, props.garment_gap)}",
        ]
        bvhs = _initial_bvhs(context, (inner, outer), props.test_frame_start)
        inner_bvh = bvhs[inner.name_full]
        outer_bvh = bvhs[outer.name_full]
        if inner_bvh is None or outer_bvh is None:
            self.report({'ERROR'}, "衣物没有可检查交叉的面，请先检查网格")
            return {'CANCELLED'}
        if inner_bvh is not None and outer_bvh is not None and inner_bvh.overlap(outer_bvh):
            lines.append("[严重] 两件衣服在开始状态存在网格交叉")
            lines.append("[建议] 先移动或编辑外层顶点留出真实间隙，不要只靠增大碰撞距离顶开")
        else:
            lines.append("[通过] 未检测到两件衣服的表面交叉")
            lines.append("[建议] 先用当前低摩擦与建议间距短测；挂住时先降摩擦，悬空时先减间距")
        if _find_cloth(inner) and _find_cloth(inner).point_cache.is_baked:
            lines.append("[警告] 内层已有烘焙，修改设置后需要重新烘焙")
        if _find_cloth(outer) and _find_cloth(outer).point_cache.is_baked:
            lines.append("[警告] 外层已有烘焙，修改设置后需要重新烘焙")
        props.garment_relation_report = "\n".join(lines)
        self.report({'INFO'}, f"已分析：{inner.name} 在内，{outer.name} 在外")
        return {'FINISHED'}


def _can_reassign_layers(operator, scene, objects):
    if any(not obj.is_editable for obj in objects):
        operator.report({'ERROR'}, "所选对象含只读链接，请先创建可编辑的本地对象")
        return False
    # Don't strand a filter when an object changes role or leaves the batch.
    current = [obj for obj in _layer_objects(scene) if obj.get(LAYER_KEY, -1) > 0]
    for obj in current:
        if not obj.is_editable:
            operator.report({'ERROR'}, f"{obj.name} 是只读衣物，请先创建可编辑的本地对象")
            return False
        if _cloth_locked(obj):
            operator.report({'ERROR'}, f"请先清除分层烘焙或断开外部缓存，再调整层级（{obj.name}）")
            return False
    for obj in current:
        _restore_layer_collision(obj)
    return True


class CDA_OT_apply_garment_relation(Operator):
    bl_idname = "cloth_distance.apply_garment_relation"
    bl_label = "应用衣层关系"
    bl_description = "设置两件衣服的顺序与外层间距。逐层烘焙后才创建内层临时碰撞，手动碰撞沿用原厚度和摩擦"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        props = context.scene.cloth_distance_advisor
        return context.mode == 'OBJECT' and props.garment_a is not None and props.garment_b is not None

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        if props.garment_a == props.garment_b:
            self.report({'ERROR'}, "衣服 A 和衣服 B 不能是同一个物体")
            return {'CANCELLED'}
        inner, outer = _relation_objects(props)
        if not all(_can_edit_cloth(self, obj) for obj in (inner, outer)):
            return {'CANCELLED'}
        if any(obj.get(LAYER_KEY) == 0 or obj.name not in context.scene.objects for obj in (inner, outer)):
            self.report({'ERROR'}, "请选择本场景的两件衣物，身体层不能作为衣物")
            return {'CANCELLED'}
        if not _can_reassign_layers(self, context.scene, (inner, outer)):
            return {'CANCELLED'}
        roles = {number: role for role, (number, _, cloth) in LAYER_NAMES.items() if cloth}
        inner_slot, outer_slot = inner.get(LAYER_KEY, 0), outer.get(LAYER_KEY, 0)
        if inner_slot in roles and outer_slot in roles and inner_slot != outer_slot:
            first, last = sorted((inner_slot, outer_slot))
        else:
            first = min(max(1, inner_slot or outer_slot - 1), max(roles) - 1)
            last = first + 1
        changed = {obj for obj, slot in ((inner, first), (outer, last)) if obj.get(LAYER_KEY) != slot}
        _forget_changed_relations(context.scene, changed)
        for previous in _layer_objects(context.scene):
            if previous == inner or previous.get(_RELATION_NEXT) == outer:
                _forget_relation(previous)
        if not _find_cloth(inner):
            inner.modifiers.new(name="Cloth", type='CLOTH')
        outer_cloth = _find_cloth(outer) or outer.modifiers.new(name="Cloth", type='CLOTH')
        inner[LAYER_KEY], inner[ROLE_KEY] = first, roles[first]
        outer[LAYER_KEY], outer[ROLE_KEY] = last, roles[last]
        inner[_RELATION_NEXT] = outer
        inner[_RELATION_GAP] = props.garment_gap * 0.5
        inner[_RELATION_FRICTION] = props.garment_friction
        outer_collision = outer_cloth.collision_settings
        inner[_RELATION_ORIGINAL] = outer_collision.distance_min
        inner[_RELATION_USE] = outer_collision.use_collision
        outer_collision.use_collision = True
        manual = _find_collision(inner)
        thickness = inner.collision.thickness_outer if manual else inner[_RELATION_GAP]
        outer_collision.distance_min = max(0.001, props.garment_gap - thickness)
        inner[_RELATION_APPLIED] = outer_collision.distance_min
        props.garment_relation_report = f"[顺序] {inner.name} → {outer.name}\n[处理] 到多层服装面板逐层烘焙"
        self.report({'INFO'}, f"已设置 {inner.name} → {outer.name}，请到多层服装面板逐层烘焙")
        return {'FINISHED'}


class CDA_OT_create_hem_exclusion(Operator):
    bl_idname = "cloth_distance.create_hem_exclusion"
    bl_label = "从选择创建下摆排除组（应急）"
    bl_description = "把外层衣服中选定的下摆顶点设为物体碰撞排除区；它们可能穿过身体和其他碰撞体，只建议用于被遮挡区域"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        props = context.scene.cloth_distance_advisor
        _inner, outer = _relation_objects(props)
        return context.mode == 'EDIT_MESH' and outer is not None and context.active_object == outer

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        _inner, outer = _relation_objects(props)
        name = props.hem_exclusion_name.strip()
        if not name:
            self.report({'ERROR'}, "排除组名称不能为空")
            return {'CANCELLED'}
        cloth = _find_cloth(outer)
        if cloth is None:
            self.report({'ERROR'}, "外层衣服没有 Cloth 修改器")
            return {'CANCELLED'}
        if not _can_edit_cloth(self, outer) or not _allow_pin_edit(self, outer, name, require_selection=True):
            return {'CANCELLED'}
        if name == cloth.settings.vertex_group_mass:
            self.report({'WARNING'}, "下摆碰撞排除组不能与固定组同名")
            return {'CANCELLED'}
        group = outer.vertex_groups.get(name) or outer.vertex_groups.new(name=name)
        count = _assign_edit_weights(outer, group, 1.0)
        if count == 0:
            self.report({'ERROR'}, "请先选择需要排除碰撞的下摆顶点")
            return {'CANCELLED'}
        cloth.collision_settings.vertex_group_object_collisions = group.name
        self.report({'WARNING'}, f"已将 {count} 个顶点设为物体碰撞排除区，注意可能穿模")
        return {'FINISHED'}


class CDA_OT_assign_layer(Operator):
    bl_idname = "cloth_distance.assign_layer"
    bl_label = "将所选物体加入该层"
    bl_description = "标记所有选中网格的服装层级，并自动补充该层必需的 Collision 或 Cloth 修改器"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        role = context.scene.cloth_distance_advisor.garment_role
        layer, label, needs_cloth = LAYER_NAMES[role]
        selected = _selected_mesh_objects(context)
        if not selected:
            self.report({'WARNING'}, "请选择可编辑的本地网格")
            return {'CANCELLED'}
        if needs_cloth and any(_cloth_locked(obj) for obj in selected):
            self.report({'WARNING'}, "先清除待加入衣服的单件烘焙，或断开外部缓存，再加入服装层")
            return {'CANCELLED'}
        if not _can_reassign_layers(self, context.scene, selected):
            return {'CANCELLED'}
        _forget_changed_relations(context.scene, {obj for obj in selected if obj.get(LAYER_KEY) != layer})
        count = 0
        for obj in selected:
            obj[LAYER_KEY] = layer
            obj[ROLE_KEY] = role
            if needs_cloth:
                if _find_cloth(obj) is None:
                    obj.modifiers.new(name="Cloth", type='CLOTH')
            else:
                _ensure_collision(obj)
            count += 1
        self.report({'INFO'}, f"已将 {count} 个网格加入“{label}”")
        return {'FINISHED'}


class CDA_OT_remove_layer(Operator):
    bl_idname = "cloth_distance.remove_layer"
    bl_label = "从层级中移除所选物体"
    bl_description = "清除所选物体的层级标记并恢复分层临时碰撞和集合，保留手动碰撞、缓存和网格数据"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(
            obj.type == 'MESH' and LAYER_KEY in obj for obj in context.selected_objects)

    def execute(self, context):
        selected = [obj for obj in context.selected_objects if obj.type == 'MESH' and LAYER_KEY in obj]
        if not _can_reassign_layers(self, context.scene, selected):
            return {'CANCELLED'}
        _forget_changed_relations(context.scene, set(selected))
        count = 0
        for obj in selected:
            if LAYER_KEY in obj:
                del obj[LAYER_KEY]
                if ROLE_KEY in obj:
                    del obj[ROLE_KEY]
                count += 1
        self.report({'INFO'}, f"已移除 {count} 个物体的层级标记")
        return {'FINISHED'}


def _layer_targets(context, objects):
    """Keep user-filtered non-cloth colliders. Never point an inner cloth at a later garment."""
    garments = [obj for obj in objects if int(obj[LAYER_KEY]) > 0]
    bodies = [obj for obj in objects if int(obj[LAYER_KEY]) == 0]
    extras = []
    for obj in context.view_layer.objects:
        if obj in objects or not obj.collision or not obj.collision.use or _find_cloth(obj):
            continue
        collider = _find_collision(obj)
        if not collider or not collider.show_viewport:
            continue
        if obj.get(PROXY_KEY) and obj.parent in garments:
            continue
        extras.append(obj)
    targets = {}
    for index, obj in enumerate(garments):
        cloth = _find_cloth(obj)
        if not cloth:
            continue
        original = _original_filter(obj, cloth)
        available = set(original.all_objects) if original else None
        required = bodies + garments[:index]
        if available is not None:
            missing = [item.name for item in required if item not in available]
            if missing:
                raise ValueError(f"{obj.name} 的碰撞集合“{original.name}”缺少：" + "、".join(missing))
        targets[obj] = required + [item for item in extras if available is None or item in available]
    return targets


def _layer_cache_error(cloth, props):
    cache = cloth.point_cache
    if cache.is_baking or cache.use_external:
        return "正在烘焙或使用外部缓存"
    if cache.is_baked and cache.is_outdated:
        return "已有缓存已过期，缓存不能复用"
    if cache.is_baked and (cache.frame_start > props.test_frame_start or cache.frame_end < props.test_frame_end):
        return (f"缓存仅覆盖 {cache.frame_start}–{cache.frame_end} 帧，"
                f"目标 {props.test_frame_start}–{props.test_frame_end} 帧")
    if cache.is_baked and not _layer_filter(cloth.id_data):
        return "未记录分层碰撞范围，缓存不能复用"
    return ""


class CDA_OT_check_layers(Operator):
    bl_idname = "cloth_distance.check_layers"
    bl_label = "检查多层服装"
    bl_description = "检查层级、修改器、缩放、初始网格交叉和缓存状态；不会修改对象"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return bool(_layer_objects(context.scene))

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        objects = _layer_objects(context.scene)
        errors = []
        warnings = []
        bodies = [obj for obj in objects if int(obj.get(LAYER_KEY, -1)) == 0]
        garments = [obj for obj in objects if int(obj.get(LAYER_KEY, -1)) > 0]
        if garments and not bodies:
            errors.append("存在服装层，但没有第 0 层身体碰撞体")
        if not garments:
            errors.append("尚未设置任何需要模拟的服装层")
        if props.test_frame_end < props.test_frame_start:
            errors.append("结束帧不能早于开始帧")
        try:
            targets = _layer_targets(context, objects)
        except ValueError as exc:
            targets = {}
            errors.append(str(exc))

        layer_counts = {}
        first_pending = None
        for obj in objects:
            layer = int(obj.get(LAYER_KEY, -1))
            layer_counts[layer] = layer_counts.get(layer, 0) + 1
            if max(abs(abs(value) - 1.0) for value in obj.scale) > 0.001:
                warnings.append(f"{obj.name}：缩放未应用")
            if obj.matrix_world.to_3x3().determinant() < 0.0:
                warnings.append(f"{obj.name}：存在负缩放，请检查法线")
            if obj.name not in context.view_layer.objects:
                errors.append(f"{obj.name}：当前视图层不可用")
            if layer > 0 and not obj.is_editable:
                errors.append(f"{obj.name}：只读链接衣物")
            collider = _find_collision(obj)
            if layer == 0 and collider is None:
                errors.append(f"{obj.name}：身体层缺少 Collision")
            elif collider and (not collider.show_viewport or (layer == 0 and not obj.collision.use)):
                if layer == 0 or obj != garments[-1]:
                    errors.append(f"{obj.name}：碰撞修改器已关闭")
            if layer > 0 and _find_cloth(obj) is None:
                errors.append(f"{obj.name}：服装层缺少 Cloth")
            cloth = _find_cloth(obj)
            if cloth and layer == 0 and cloth.show_viewport and cloth.collision_settings.use_collision:
                allowed = cloth.collision_settings.collection
                if not allowed or any(item.name in allowed.all_objects for item in garments):
                    errors.append(f"{obj.name}：身体层的布料会反向依赖服装")
            if cloth and layer > 0:
                if not cloth.show_viewport or not cloth.collision_settings.use_collision:
                    errors.append(f"{obj.name}：布料修改器或物体碰撞已关闭")
                issue = _layer_cache_error(cloth, props)
                if issue:
                    errors.append(f"{obj.name}：{issue}")
                elif cloth.point_cache.is_baked:
                    if first_pending is not None:
                        errors.append(f"{obj.name}：前层 {first_pending.name} 未烘焙，后层缓存不能复用")
                    elif obj in targets and _layer_filter(obj) and (
                            cloth.collision_settings.collection != _layer_filter(obj)
                            or set(_layer_filter(obj).all_objects) != set(targets[obj])):
                        errors.append(f"{obj.name}：碰撞范围已变化，缓存不能复用")
                    else:
                        warnings.append(f"{obj.name}：已有烘焙，本次会复用")
                elif first_pending is None:
                    first_pending = obj
        for layer, count in layer_counts.items():
            if layer > 0 and count > 1:
                warnings.append(f"第 {layer} 层有 {count} 个物体，将按名称依次烘焙")

        bvh_cache = _initial_bvhs(context, objects, props.test_frame_start) if not errors else {}
        for index, inner in enumerate(objects):
            if not bvh_cache:
                break
            inner_bvh = bvh_cache[inner.name_full]
            if inner_bvh is None:
                errors.append(f"{inner.name}：没有可检查交叉的面")
                continue
            for outer in objects[index + 1:]:
                if inner not in targets.get(outer, ()):
                    continue
                outer_bvh = bvh_cache[outer.name_full]
                if outer_bvh is not None and inner_bvh.overlap(outer_bvh):
                    errors.append(f"初始交叉：{inner.name} ↔ {outer.name}")

        props.multilayer_errors = len(errors)
        props.multilayer_warnings = len(warnings)
        def resolve_multilayer(issue):
            if "会反向依赖服装" in issue:
                return "身体层使用独立碰撞代理，或在身体的布料碰撞集合里排除全部服装"
            if "碰撞集合" in issue:
                return "在布料 → 碰撞中将缺少的物体加入原集合，或清空集合栏位以允许自动分层"
            if "缓存仅覆盖" in issue or "缓存不能复用" in issue:
                return "确认起止帧，点击“清除分层烘焙与临时碰撞”后从内到外重新烘焙"
            if "正在烘焙" in issue:
                return "等待烘焙结束，或先断开此衣物的外部缓存"
            if "已关闭" in issue:
                return "打开对应修改器的视图显示，并启用布料物体碰撞或碰撞体"
            if "不可用" in issue or "只读链接" in issue:
                return "在当前视图层启用对象所在集合，并确认服装可编辑"
            if "结束帧" in issue:
                return "设置有效的测试起止帧"
            if "没有第 0 层" in issue:
                return "选择简化身体网格，设为“0 — 身体碰撞体”，再点击“加入该层”"
            if "尚未设置任何" in issue:
                return "逐件选择需要模拟的衣服，指定内层、中层、外层或大袖并加入对应层"
            if "身体层缺少 Collision" in issue:
                return "重新选择该身体对象并加入第 0 层，插件会自动补充 Collision"
            if "服装层缺少 Cloth" in issue:
                return "重新选择该衣服并加入原服装层，插件会自动补充 Cloth"
            if "初始交叉" in issue:
                return "在开始帧编辑外层衣服，使相邻两层之间保留少量可见间隙"
            if "负缩放" in issue:
                return "清除分层烘焙，应用缩放后重新计算外侧法线，再检查层级"
            if "缩放未应用" in issue:
                return "先点击“清除分层烘焙与临时碰撞”，再在物体模式按 Ctrl+A → 缩放"
            if "已有烘焙" in issue:
                return "若更改过参数或动画，先清除分层烘焙，否则可直接继续"
            if "按名称依次烘焙" in issue:
                return "需要互相作用的同层部件建议合并；互不接触时可以保持分开"
            if "没有可检查交叉的面" in issue:
                return "确认对象包含有效面；只有点或边的对象不能进行衣层交叉检查"
            return None

        if errors or warnings:
            props.multilayer_report = _paired_issue_report(errors, warnings, [], resolve_multilayer)
        else:
            props.multilayer_report = "[通过] 层级、修改器与初始交叉检查均通过"
        self.report({'WARNING' if errors or warnings else 'INFO'},
                    f"多层检查完成：{len(errors)} 严重，{len(warnings)} 警告")
        return {'FINISHED'}


def _move_collision_after_cloth(obj):
    cloth = _find_cloth(obj)
    collision = _find_collision(obj)
    if cloth is None or collision is None:
        return
    cloth_index = list(obj.modifiers).index(cloth)
    collision_index = list(obj.modifiers).index(collision)
    if collision_index < cloth_index:
        obj.modifiers.move(collision_index, cloth_index)


def _free_layer_cache(context, obj, cache):
    with _cache_context(context, obj, cache):
        result = bpy.ops.ptcache.free_bake()
    return 'FINISHED' in result and not cache.is_baked


def _rollback_layer_bake(context, changed_caches, new_filters, new_colliders):
    problems = []
    for obj, previous in reversed(changed_caches):
        cache = _find_cloth(obj).point_cache
        try:
            if cache.is_baked and not _free_layer_cache(context, obj, cache):
                problems.append(obj.name)
                continue
            for key, value in previous.items():
                if getattr(cache, key) != value:
                    setattr(cache, key, value)
        except (RuntimeError, AttributeError, TypeError, ValueError):
            problems.append(obj.name)
    for obj in reversed(new_colliders):
        try:
            _restore_layer_modifier(obj)
        except RuntimeError:
            problems.append(obj.name)
    for obj in reversed(new_filters):
        _drop_layer_filter(obj)
    return problems


class CDA_OT_bake_layers(Operator):
    bl_idname = "cloth_distance.bake_layers"
    bl_label = "从内到外逐层烘焙"
    bl_description = "先检查多层服装，再按身体、内层、中层、外层、大袖的顺序烘焙；已完成层会成为后续层碰撞体"

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(_layer_objects(context.scene))

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        bpy.ops.cloth_distance.check_layers()
        if props.multilayer_errors:
            self.report({'ERROR'}, "存在严重问题，已停止烘焙；请查看多层检查报告")
            return {'CANCELLED'}
        if props.test_frame_end < props.test_frame_start:
            self.report({'ERROR'}, "结束帧不能早于开始帧")
            return {'CANCELLED'}

        scene = context.scene
        objects = _layer_objects(scene)
        targets = _layer_targets(context, objects)
        garments = list(targets)
        for obj in garments:
            cache = _find_cloth(obj).point_cache
            if not cache.is_baked:
                ok, storage = _validate_cache_storage(props, cache)
                if not ok:
                    self.report({'ERROR'}, f"{obj.name}：{storage}")
                    return {'CANCELLED'}
        previous_frame = scene.frame_current, scene.frame_subframe
        changed_caches, new_filters, new_colliders = [], [], []
        try:
            # Restrict every cloth before adding even one collider. This also
            # excludes an outer garment with a manually enabled Collision modifier.
            for obj in garments:
                if _layer_filter(obj) is None:
                    new_filters.append(obj)
                _apply_layer_filter(obj, targets[obj])
            for obj in garments:
                cache = _find_cloth(obj).point_cache
                if not cache.is_baked:
                    previous = _cache_snapshot(cache)
                    changed_caches.append((obj, previous))
                    configured, storage = _configure_cache_storage(props, cache)
                    if not configured:
                        raise RuntimeError(storage)
                    cache.frame_start = props.test_frame_start
                    cache.frame_end = props.test_frame_end
                    scene.frame_set(props.test_frame_start)
                    with _cache_context(context, obj, cache):
                        result = bpy.ops.ptcache.bake(bake=True)
                    if 'FINISHED' not in result or not cache.is_baked:
                        raise RuntimeError("布料烘焙未完成")
                if obj != garments[-1]:
                    if LAYER_AUTO_COLLISION_KEY not in obj and LAYER_COLLISION_PREV_USE_KEY not in obj:
                        new_colliders.append(obj)
                    _ensure_layer_collision(obj, garments[garments.index(obj)+1:])
                    _move_collision_after_cloth(obj)
            _restore_layer_modifier(garments[-1])
        except (RuntimeError, AttributeError, TypeError, ValueError, ReferenceError) as exc:
            problems = _rollback_layer_bake(context, changed_caches, new_filters, new_colliders)
            detail = "，请检查未恢复对象：" + "、".join(problems) if problems else ""
            self.report({'ERROR'}, f"{obj.name} 烘焙失败：{exc}{detail}")
            return {'CANCELLED'}
        finally:
            if (scene.frame_current, scene.frame_subframe) != previous_frame:
                scene.frame_set(previous_frame[0], subframe=previous_frame[1])
        completed = len(changed_caches)
        self.report({'INFO'}, f"逐层完成：新烘焙 {completed} 件，复用 {len(garments)-completed} 件")
        return {'FINISHED'}


class CDA_OT_clear_layer_bakes(Operator):
    bl_idname = "cloth_distance.clear_layer_bakes"
    bl_label = "清除分层烘焙与临时碰撞"
    bl_description = "清除本场景第 1 层起所有服装的布料烘焙和自动碰撞，恢复原集合和手动碰撞，保留第 0 层"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj[LAYER_KEY] > 0 for obj in _layer_objects(context.scene))

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "清除所有服装层烘焙？",
                               "第 1 层起的布料缓存需要重烤。将恢复原碰撞集合，保留身体层和手动碰撞")

    def execute(self, context):
        cleared = 0
        removed_collisions = 0
        failed = []
        garments = [obj for obj in reversed(_layer_objects(context.scene)) if int(obj[LAYER_KEY]) > 0]
        for obj in garments:
            cloth = _find_cloth(obj)
            if not obj.is_editable or (cloth and (cloth.point_cache.is_baking or cloth.point_cache.use_external)):
                self.report({'ERROR'}, f"{obj.name} 只读、烘焙中或正在读取外部缓存，已停止清除")
                return {'CANCELLED'}
        for obj in garments:
            cloth = _find_cloth(obj)
            if cloth is not None and cloth.point_cache.is_baked:
                try:
                    if _free_layer_cache(context, obj, cloth.point_cache):
                        cleared += 1
                    else:
                        failed.append(obj.name)
                except RuntimeError:
                    failed.append(obj.name)
                if failed:
                    break
        if failed:
            self.report({'WARNING'}, f"已清除 {cleared} 项，保留碰撞。以下缓存无法清除：" + "、".join(failed))
            return {'CANCELLED'}
        for obj in garments:
            if _restore_layer_collision(obj):
                removed_collisions += 1
        self.report({'INFO'}, f"已清除 {cleared} 个缓存、{removed_collisions} 个自动临时碰撞；用户碰撞已保留")
        return {'FINISHED'}


class CDA_OT_diagnose_symptom(Operator):
    bl_idname = "cloth_distance.diagnose_symptom"
    bl_label = "分析当前布料"
    bl_description = "只读取活动布料的网格和物理参数，根据所选现象列出可能原因与处理顺序；不会修改模型"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        cloth = _find_cloth(obj)
        if cloth is None:
            props.diagnose_report = ("[可能原因] 活动物体没有 Cloth 修改器\n"
                                     "[处理] 先在极速、基础或专业模式运行“重新分析并应用”")
            self.report({'WARNING'}, "活动对象没有 Cloth 修改器")
            return {'FINISHED'}

        settings = cloth.settings
        collision = cloth.collision_settings
        symptom = props.diagnose_symptom
        pairs = []

        def add(reason, action):
            pairs.append((reason, action))

        if symptom == 'PENETRATION':
            if not collision.use_collision:
                add("物体碰撞尚未启用", "运行“重新分析并应用”，或在 Cloth 碰撞设置中启用物体碰撞")
            if settings.quality < 8:
                add(f"质量步数只有 {settings.quality}", "普通衣服提高到至少 8；长裙、大袖或快速动作建议 12–16")
            if collision.collision_quality < 4:
                add(f"碰撞质量只有 {collision.collision_quality}", "提高到至少 4；快速动作或多层衣服建议 6–10")
            selected_colliders = [item for item in context.selected_objects
                                  if item != obj and item.type == 'MESH']
            if not selected_colliders:
                add("当前没有同时选中的碰撞体", "需要逐帧定位时：最后选择布料为活动对象，再加选身体或其他碰撞体")
            add("开始帧可能已经发生交叉", "先检查第 1 帧并手动留出真实间隙；不要只靠增大距离把衣服顶开")
            add("快速动作可能跨过碰撞表面", "先提高碰撞质量；仍穿模时使用平滑、封闭的低模碰撞代理")
        elif symptom == 'CURLING':
            try:
                p10 = _object_edge_p10(obj)
            except (ReferenceError, ValueError):
                p10 = 0.0
            if p10 > 0.0 and collision.self_distance_min > p10 * 0.45:
                add("自碰撞距离接近局部边长的一半", "降低自碰撞距离并清除缓存，先测试 20–50 帧")
            if settings.bending_stiffness < 0.3:
                add(f"弯曲刚度较低（{settings.bending_stiffness:.3g}）", "小幅提高弯曲刚度和弯曲阻尼，不要先增大碰撞距离")
            add("固定区边缘可能从完全固定突然跳到自由", "运行固定权重检查，并在边界使用“平滑所选固定权重”")
            add("碰撞总厚度可能把衣边持续顶起", "同时检查衣服物体碰撞距离和身体外部厚度，过大时一起小幅降低")
        elif symptom == 'JITTER':
            if settings.quality < 10:
                add(f"质量步数为 {settings.quality}", "提高到 10–16，再清除缓存进行短范围测试")
            if settings.tension_damping < 5.0 or settings.bending_damping < 0.5:
                add("结构或弯曲阻尼偏低", "适当提高结构阻尼与弯曲阻尼，减少高频往复振动")
            if collision.self_friction > 8.0:
                add(f"自碰撞摩擦较高（{collision.self_friction:.2f}）", "降低自摩擦，避免褶皱互相锁住后反复弹跳")
            add("局部可能被夹在两个碰撞体或衣层之间", "检查开始帧间隙；多层衣服先降低摩擦，再确认层间距离")
            add("局部网格可能过密或存在重合点", "运行网格清理和密度可视化，重点检查持续抖动区域")
        elif symptom == 'INFLATED':
            add("自碰撞距离或身体外部厚度可能过大", "重新分析距离；同时小幅降低两者，不要只调整其中一项")
            add("碰撞体法线可能朝内", "编辑模式全选碰撞体并按 Shift+N 重算法线，再清除缓存")
            add("多层衣服的总层间距可能过大", "在衣层关系中降低建议层间距，并用 20–50 帧短测")
        elif symptom == 'TOO_SOFT':
            add("结构刚度不足", "提高拉伸、压缩和剪切刚度；每次小幅调整后短测")
            add("弯曲刚度过低", "提高弯曲刚度；厚布和外套需要明显高于丝绸或飘带")
            add("固定区域可能太窄", "显示固定权重，适当扩大固定区并保留柔和过渡")
        elif symptom == 'TOO_STIFF':
            add("弯曲刚度或弯曲阻尼可能过高", "先降低弯曲刚度，再根据持续摆动情况降低阻尼")
            add("固定区域可能覆盖过宽", "显示固定权重，缩小完全固定范围并平滑边缘")
            add("空气阻尼可能过高", "降低空气阻尼，观察衣摆能否恢复自然跟随")
        elif symptom == 'LAYER_STUCK':
            add("层间摩擦可能过高", "优先降低内外层摩擦，长下摆建议使用较低摩擦")
            add("相邻衣层开始帧已经交叉", "编辑外层网格留出少量可见间隙，再从内到外逐层烘焙")
            add("层间距离可能过小或过大", "运行衣层关系分析；穿模时小幅增加，悬空时小幅降低")
        else:
            add("风力强度或随机扰动可能过大", "先把随机扰动降到 0，并用较小风力确认基础碰撞稳定")
            add("布料自身参数尚未稳定", "关闭测试风短测；无风时正常后，再逐步增加风力")
            add("质量步数不足可能放大风力抖动", "长裙或大袖建议质量步数 12–16、碰撞质量 6–10")

        lines = []
        for reason, action in pairs:
            lines.extend(("[可能原因] " + reason, "[处理] " + action))
        props.diagnose_report = "\n".join(lines)
        self.report({'INFO'}, f"诊断完成：列出 {len(pairs)} 项排查建议")
        return {'FINISHED'}


DIAGNOSE_FIX_LABELS = {
    'PENETRATION': "提高解算与碰撞质量，并启用碰撞",
    'CURLING': "降低自碰撞距离，增加弯曲稳定性",
    'JITTER': "提高质量与阻尼，降低过高自摩擦",
    'INFLATED': "将布料碰撞距离降低 20%",
    'TOO_SOFT': "将结构与弯曲刚度提高 25%",
    'TOO_STIFF': "将结构、弯曲和空气阻尼降低 20%",
    'LAYER_STUCK': "降低自摩擦与自碰撞距离",
    'WIND': "将测试风降低 30%，随机扰动归零",
}


class CDA_OT_apply_diagnose_fix(Operator):
    bl_idname = "cloth_distance.apply_diagnose_fix"
    bl_label = "应用建议修正"
    bl_description = "按当前诊断类型修改一组保守、可撤销的 Cloth 参数；不会修改网格、权重、碰撞体形状或自动清除缓存"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and _find_cloth(obj) is not None

    def execute(self, context):
        obj = context.active_object
        props = context.scene.cloth_distance_advisor
        cloth = _find_cloth(obj)
        settings = cloth.settings
        collision = cloth.collision_settings
        if not _can_edit_cloth(self, obj):
            return {'CANCELLED'}
        symptom = props.diagnose_symptom
        changed = []

        if symptom == 'PENETRATION':
            settings.quality = max(settings.quality, 12)
            collision.collision_quality = max(collision.collision_quality, 8)
            collision.use_collision = True
            collision.use_self_collision = True
            changed.append("质量≥12、碰撞质量≥8，并启用物体碰撞和自碰撞")
        elif symptom == 'CURLING':
            collision.self_distance_min = max(0.001, collision.self_distance_min * 0.85)
            settings.bending_stiffness = max(settings.bending_stiffness, 0.40)
            settings.bending_damping = max(settings.bending_damping, 1.00)
            changed.append("自碰撞距离降低15%，弯曲刚度≥0.4、弯曲阻尼≥1")
        elif symptom == 'JITTER':
            settings.quality = max(settings.quality, 14)
            collision.collision_quality = max(collision.collision_quality, 8)
            settings.tension_damping = max(settings.tension_damping, 6.0)
            settings.compression_damping = max(settings.compression_damping, 6.0)
            settings.shear_damping = max(settings.shear_damping, 6.0)
            settings.bending_damping = max(settings.bending_damping, 1.0)
            collision.self_friction = min(collision.self_friction, 6.0)
            changed.append("质量≥14、碰撞≥8、结构阻尼≥6，并限制自摩擦≤6")
        elif symptom == 'INFLATED':
            collision.distance_min = max(0.001, collision.distance_min * 0.80)
            collision.self_distance_min = max(0.001, collision.self_distance_min * 0.80)
            changed.append("物体碰撞距离和自碰撞距离均降低20%")
        elif symptom == 'TOO_SOFT':
            settings.tension_stiffness = min(10000.0, settings.tension_stiffness * 1.25)
            settings.compression_stiffness = min(10000.0, settings.compression_stiffness * 1.25)
            settings.shear_stiffness = min(10000.0, settings.shear_stiffness * 1.25)
            settings.bending_stiffness = min(10000.0, settings.bending_stiffness * 1.25)
            changed.append("拉伸、压缩、剪切和弯曲刚度提高25%")
        elif symptom == 'TOO_STIFF':
            settings.tension_stiffness *= 0.80
            settings.compression_stiffness *= 0.80
            settings.shear_stiffness *= 0.80
            settings.bending_stiffness *= 0.80
            settings.air_damping *= 0.80
            changed.append("结构刚度、弯曲刚度和空气阻尼降低20%")
        elif symptom == 'LAYER_STUCK':
            collision.self_friction = min(collision.self_friction, 2.0)
            collision.self_distance_min = max(0.001, collision.self_distance_min * 0.90)
            changed.append("自摩擦限制为≤2，自碰撞距离降低10%")
        else:
            props.wind_strength *= 0.70
            props.wind_noise = 0.0
            for wind in _test_winds(context.scene, obj):
                wind.field.strength = props.wind_strength
                wind.field.noise = 0.0
            changed.append("测试风强度降低30%，随机扰动归零")

        props.diagnose_report += ("\n[已修改] " + "；".join(changed)
                                  + "\n[下一步] 清除旧缓存，再测试20–50帧；无改善可按 Ctrl+Z 撤销")
        if cloth.point_cache.is_baked:
            self.report({'WARNING'}, "参数已修改，但当前仍有烘焙缓存；请先清除烘焙再测试")
        else:
            self.report({'INFO'}, "已应用保守修正；请清除旧缓存并短范围测试")
        return {'FINISHED'}


def _penetration_mesh_signature(mesh, include_coords=True):
    """Compare index order, not just vertex count; detect later base-mesh edits."""
    from array import array
    digest = hashlib.sha256()
    digest.update(str((len(mesh.vertices), len(mesh.edges), len(mesh.loops),
                       len(mesh.polygons))).encode('ascii'))
    fields = [(mesh.edges, 'vertices', 2, 'i'), (mesh.loops, 'vertex_index', 1, 'i'),
              (mesh.polygons, 'loop_start', 1, 'i')]
    if include_coords:
        fields.append((mesh.vertices, 'co', 3, 'f'))
    for collection, prop, width, kind in fields:
        if collection:
            values = array(kind, [0]) * (len(collection) * width)
            collection.foreach_get(prop, values)
            digest.update(values)
    return digest.hexdigest()


def _evaluated_world_geometry(obj, depsgraph, polygons=True):
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        world = evaluated.matrix_world
        if not mesh.vertices or not mesh.polygons:
            raise ValueError(f"{obj.name} 没有有效网格面")
        vertices = [world @ vertex.co for vertex in mesh.vertices]
        faces = [tuple(poly.vertices) for poly in mesh.polygons] if polygons else []
        return vertices, faces
    finally:
        evaluated.to_mesh_clear()


class CDA_OT_detect_penetration(Operator):
    bl_idname = "cloth_distance.detect_penetration"
    bl_label = "开始逐帧检测"
    bl_description = "活动对象作为布料，其他选中网格作为碰撞体；分帧检测疑似穿入，可按 Esc 取消"
    bl_options = {'REGISTER'}

    _timer = None

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (context.mode == 'OBJECT' and obj is not None and obj.type == 'MESH' and _find_cloth(obj) is not None
                and any(other.type == 'MESH' and other != obj for other in context.selected_objects))

    def invoke(self, context, _event):
        props = context.scene.cloth_distance_advisor
        self._scene = context.scene
        self._cloth = context.active_object
        self._colliders = [obj for obj in context.selected_objects
                           if obj.type == 'MESH' and obj != self._cloth]
        start = min(props.test_frame_start, props.test_frame_end)
        end = max(props.test_frame_start, props.test_frame_end)
        base_step, vertex_stride, max_samples, max_vertex_samples = {
            'QUICK': (10, 4, 60, 20000),
            'STANDARD': (5, 2, 120, 75000),
            'PRECISE': (1, 1, 250, 250000),
        }[props.penetration_level]
        span = max(0, end - start)
        limited_step = max(base_step, (span + max_samples - 2) // max(1, max_samples - 1))
        self._frames = list(range(start, end + 1, limited_step))
        if not self._frames or self._frames[-1] != end:
            self._frames.append(end)
        self._vertex_stride = vertex_stride
        self._max_vertex_samples = max_vertex_samples
        self._largest_effective_stride = vertex_stride
        self._index = 0
        self._results = []
        self._worst_vertices = []
        self._worst_signature = ""
        self._failure_detail = ""
        self._failed_frames = []
        self._original_frame = context.scene.frame_current
        self._original_subframe = context.scene.frame_subframe
        self._tolerance = props.penetration_tolerance
        self._cancelled = False
        props.penetration_vertices = ""
        props.penetration_source = None
        props.penetration_mesh_signature = ""
        props.penetration_worst_count = 0
        props.penetration_worst_frame = 0
        props.penetration_status = f"准备检测 {len(self._frames)} 个采样帧"
        props.penetration_report = "检测进行中；可按 Esc 取消"
        context.window_manager.progress_begin(0, len(self._frames))
        self._timer = context.window_manager.event_timer_add(0.05, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' or context.scene != self._scene or context.mode != 'OBJECT':
            self._cancelled = True
            return self._finish(context)
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        if self._index >= len(self._frames):
            return self._finish(context)

        frame = self._frames[self._index]
        try:
            context.scene.frame_set(frame)
            depsgraph = context.evaluated_depsgraph_get()
            depsgraph.update()
            cloth_vertices, _faces = _evaluated_world_geometry(self._cloth, depsgraph, polygons=False)
            trees = []
            for collider in self._colliders:
                vertices, faces = _evaluated_world_geometry(collider, depsgraph, polygons=True)
                trees.append(BVHTree.FromPolygons(vertices, faces, all_triangles=False))
            if not trees:
                raise ValueError("没有可检测的碰撞体")
            suspect = []
            tolerance = self._tolerance
            safety_stride = max(1, (len(cloth_vertices) + self._max_vertex_samples - 1)
                                // self._max_vertex_samples)
            effective_stride = max(self._vertex_stride, safety_stride)
            self._largest_effective_stride = max(self._largest_effective_stride, effective_stride)
            for vertex_index in range(0, len(cloth_vertices), effective_stride):
                point = cloth_vertices[vertex_index]
                for tree in trees:
                    location, normal, _poly, distance = tree.find_nearest(point)
                    if location is None or not normal or not normal.length_squared or distance is None:
                        raise ValueError("碰撞网格缺少有效的最近面或法线")
                    if (point - location).dot(normal) < -tolerance:
                        suspect.append(vertex_index)
                        break
            if len(suspect) > len(self._worst_vertices):
                base = self._cloth.data
                evaluated = self._cloth.evaluated_get(depsgraph).data
                mapped = (_penetration_mesh_signature(base, False)
                          == _penetration_mesh_signature(evaluated, False))
                self._worst_signature = _penetration_mesh_signature(base) if mapped else ""
                self._worst_vertices = suspect
            self._results.append((frame, len(suspect)))
        except (ReferenceError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
            self._failed_frames.append(frame)
            if not self._failure_detail:
                self._failure_detail = str(exc)
                self.report({'WARNING'}, f"第 {frame} 帧检测失败：{exc}")

        self._index += 1
        props = context.scene.cloth_distance_advisor
        props.penetration_status = f"检测中：{self._index}/{len(self._frames)}（当前第 {frame} 帧）"
        context.window_manager.progress_update(self._index)
        return {'RUNNING_MODAL'}

    def _finish(self, context):
        scene = getattr(self, "_scene", context.scene)
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        context.window_manager.progress_end()
        scene.frame_set(self._original_frame, subframe=getattr(self, "_original_subframe", 0.0))
        props = scene.cloth_distance_advisor
        if self._cancelled:
            props.penetration_status = "检测已取消"
            props.penetration_report = "[提示] 检测已取消，已恢复原时间帧"
            return {'CANCELLED'}

        worst_frame, worst_count = max(self._results, key=lambda item: item[1], default=(0, 0))
        worst_vertices = getattr(self, "_worst_vertices", [])
        affected = [(frame, count) for frame, count in self._results if count]
        props.penetration_worst_frame = worst_frame
        props.penetration_worst_count = worst_count
        props.penetration_mesh_signature = getattr(self, "_worst_signature", "")
        props.penetration_vertices = (",".join(map(str, worst_vertices))
                                      if props.penetration_mesh_signature else "")
        props.penetration_source = self._cloth if worst_count else None
        props.penetration_status = f"检测完成：{len(self._results)}/{len(self._frames)} 个采样帧有效"
        if affected:
            details = "、".join(f"{frame}帧({count})" for frame, count in affected[:8])
            if len(affected) > 8:
                details += f"……共 {len(affected)} 帧"
            props.penetration_report = (
                f"[疑似] 发现 {len(affected)} 个采样帧存在穿入顶点\n"
                f"[最严重] 第 {worst_frame} 帧，采样中发现 {len(worst_vertices)} 个疑似顶点\n"
                f"[采样] 有效 {len(self._results)}/{len(self._frames)} 帧；顶点步长 {self._largest_effective_stride}\n"
                f"[帧] {details}\n"
                "[处理] 跳转最严重帧检查；确认后再按问题诊断建议调整参数\n"
                "[说明] 结果依赖碰撞体封闭性和法线方向，开放或反向法线会产生误报")
            if not props.penetration_mesh_signature:
                props.penetration_report += ("\n[警告] 修改器改变了网格拓扑，无法对应原始顶点"
                                             "\n[处理] 仍可跳转查看；暂时关闭细分等修改器并重新检测后再建组")
        else:
            props.penetration_report = (
                "[通过] 成功检测的采样帧中未发现疑似穿入顶点\n"
                f"[采样] 有效 {len(self._results)}/{len(self._frames)} 帧；顶点步长 {self._largest_effective_stride}\n"
                "[说明] 快速和标准模式属于抽样检测；仍有穿模时缩短帧范围并改用精细模式")
        if self._failed_frames:
            failures = '、'.join(map(str, self._failed_frames[:12]))
            if not self._results:
                props.penetration_report = '[严重] 没有成功检测的采样帧'
            elif not affected:
                props.penetration_report = props.penetration_report.replace("[通过]", "[部分结果]")
            props.penetration_report += (f'\n[警告] {len(self._failed_frames)} 帧检测失败：{failures}'
                                         '\n[处理] 检查碰撞网格与修改器后重试；失败帧不能判断为正常')
            if getattr(self, "_failure_detail", ""):
                props.penetration_report += f"\n[原因] {self._failure_detail}"
        return {'FINISHED'}

    def cancel(self, context):
        self._cancelled = True
        self._finish(context)


class CDA_OT_jump_penetration_frame(Operator):
    bl_idname = "cloth_distance.jump_penetration_frame"
    bl_label = "跳转最严重帧"
    bl_description = "跳转到最近检测中疑似穿模顶点最多的帧"

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        obj = props.penetration_source
        if not props.penetration_worst_count or not obj or obj.name not in context.view_layer.objects:
            self.report({'WARNING'}, "当前视图层没有可跳转的检测结果，请重新检测")
            return {'CANCELLED'}
        context.scene.frame_set(props.penetration_worst_frame)
        if props.penetration_source is not None:
            context.view_layer.objects.active = props.penetration_source
            props.penetration_source.select_set(True)
        bpy.ops.cloth_distance.show_penetration_solutions('INVOKE_DEFAULT')
        return {'FINISHED'}


class CDA_OT_show_penetration_solutions(Operator):
    bl_idname = "cloth_distance.show_penetration_solutions"
    bl_label = "最严重帧处理建议"
    bl_description = "查看当前最严重穿模帧的确认方法和建议处理顺序"
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=590)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = props.penetration_source
        title = layout.box()
        if obj is not None:
            title.label(text=f"布料：{obj.name}  |  第 {props.penetration_worst_frame} 帧", icon='ERROR')
        else:
            title.label(text=f"第 {props.penetration_worst_frame} 帧", icon='ERROR')
        title.label(text=f"采样中发现 {props.penetration_worst_count} 个疑似穿入顶点")

        steps = layout.box()
        steps.label(text="建议按以下顺序处理", icon='INFO')
        steps.label(text="1. 先目视确认是否真穿模；开放碰撞体、反向法线可能造成误报")
        steps.label(text="2. 若第1帧已经相交，先移动衣服或身体留出间隙，不要只加大距离")
        steps.label(text="3. 清除旧缓存；质量步数建议至少12，碰撞质量建议至少8")
        steps.label(text="4. 仍穿模时小幅增加物体碰撞距离；每次调整后只短测20–50帧")
        steps.label(text="5. 快速动作仍穿透时，使用平滑封闭的低模碰撞代理")
        steps.label(text="6. 多层衣服必须从内到外烘焙，让已烘焙内层成为下一层碰撞体")

        note = layout.box()
        note.alert = True
        note.label(text="不要一次把碰撞距离调得很大，否则容易悬空、鼓包或卷边", icon='ERROR')
        note.label(text="自碰撞主要防止布料穿过自身，不能代替身体的物体碰撞")

    def execute(self, _context):
        return {'FINISHED'}


class CDA_OT_create_penetration_group(Operator):
    bl_idname = "cloth_distance.create_penetration_group"
    bl_label = "创建问题顶点组"
    bl_description = "在检测对象上新建问题顶点组，不覆盖已有组。原网格变更或无法确认顶点对应关系时，请重新检测"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        obj = props.penetration_source
        if obj is None or obj.type != 'MESH':
            self.report({'ERROR'}, "最近检测的布料对象已不存在")
            return {'CANCELLED'}
        if context.mode != 'OBJECT' or obj.name not in context.view_layer.objects or not obj.visible_get():
            self.report({'ERROR'}, "请回到物体模式，并在当前视图层显示检测对象")
            return {'CANCELLED'}
        if (not props.penetration_mesh_signature or
                props.penetration_mesh_signature != _penetration_mesh_signature(obj.data)):
            self.report({'WARNING'}, "顶点无法对应或原网格已变更，请关闭改变拓扑的修改器后重新检测")
            return {'CANCELLED'}
        indices = [int(value) for value in props.penetration_vertices.split(',') if value]
        if len(indices) != props.penetration_worst_count or any(i < 0 or i >= len(obj.data.vertices) for i in indices):
            self.report({'ERROR'}, "检测结果与原网格不符，请重新检测")
            return {'CANCELLED'}
        if not indices:
            self.report({'WARNING'}, "最近检测没有可写入的疑似顶点")
            return {'CANCELLED'}
        group = obj.vertex_groups.new(name="CA_Penetration_Check")
        group.add(indices, 1.0, 'REPLACE')
        context.view_layer.objects.active = obj
        obj.select_set(True)
        self.report({'INFO'}, f"已写入 {group.name}，共 {len(indices)} 个疑似顶点")
        return {'FINISHED'}


def _mmd_root_object(obj):
    current = obj
    while current is not None:
        if getattr(current, "mmd_type", 'NONE') == 'ROOT' and hasattr(current, "mmd_root"):
            return current
        current = current.parent
    if obj is None:
        return None
    for candidate in bpy.context.scene.objects:
        if getattr(candidate, "mmd_type", 'NONE') != 'ROOT' or not hasattr(candidate, "mmd_root"):
            continue
        current = obj
        while current is not None:
            if current == candidate:
                return candidate
            current = current.parent
    return None


def _action_fcurves(action, slot=None):
    """A layered action can carry curves of multiple rigs with identical bone names."""
    if action is None:
        return []
    if not hasattr(action, "slots"):
        return list(action.fcurves)
    if slot is None:
        return []
    return [curve for layer in action.layers for strip in layer.strips
            for bag in getattr(strip, "channelbags", ()) if bag.slot == slot
            for curve in bag.fcurves]


def _count_bone_keys(armature, bone_names, frame_start, frame_end):
    """Require all active transform channels at every requested integer frame."""
    animation = armature.animation_data
    if not animation or not animation.action:
        return 0, 0, set()
    curves = {(c.data_path, c.array_index): c
              for c in _action_fcurves(animation.action, getattr(animation, "action_slot", None))
              if not c.mute and not (c.group and c.group.mute)}
    complete = set()
    curve_count = keys = 0
    for name in bone_names:
        bone = armature.pose.bones.get(name)
        if not bone:
            continue
        rotation, size = {'QUATERNION': ('rotation_quaternion', 4),
                          'AXIS_ANGLE': ('rotation_axis_angle', 4)}.get(bone.rotation_mode, ('rotation_euler', 3))
        passed = True
        for prop, dimensions in (('location', 3), (rotation, size), ('scale', 3)):
            path = bone.path_from_id(prop)
            for axis in range(dimensions):
                curve = curves.get((path, axis))
                if curve is None:
                    passed = False
                    continue
                curve_count += 1
                # One channel at a time to bound memory even on long actions.
                frames = {round(x) for key in curve.keyframe_points for x in (key.co.x,)
                          if frame_start <= round(x) <= frame_end and abs(x - round(x)) <= 1e-4}
                keys += len(frames)
                if len(frames) != frame_end - frame_start + 1:
                    passed = False
        if passed:
            complete.add(name)
    return curve_count, keys, complete


def _forget_mmd_bake(props):
    props.mmd_bake_success = False
    props.mmd_physics_needs_disable = False
    props.mmd_record_root = props.mmd_record_armature = props.mmd_record_action = None
    props.mmd_baked_bones = props.mmd_baked_action = props.mmd_record_slot = ""


def _mmd_frames(props):
    return tuple(sorted((props.mmd_frame_start, props.mmd_frame_end)))


def _mmd_cache_problem(scene, start, end):
    world = scene.rigidbody_world
    if not world or not world.point_cache.is_baked or world.point_cache.is_baking:
        return "请先完成刚体世界烘焙，再记录骨骼"
    cache = world.point_cache
    if getattr(cache, "is_outdated", False):
        return "刚体缓存已过期，请清除并重新计算"
    if cache.frame_start > start or cache.frame_end < end:
        return f"刚体缓存 {cache.frame_start}–{cache.frame_end} 未覆盖所选范围 {start}–{end}"
    return ""


def _mmd_record_problem(context):
    props = context.scene.cloth_distance_advisor
    rig = props.mmd_record_armature
    if not rig or not props.mmd_record_root or not props.mmd_record_action:
        return "缺少完整的烘焙记录，请重新烘焙所选骨骼"
    if rig != context.active_object or _mmd_root_object(rig) != props.mmd_record_root:
        return "请选回烘焙时的模型骨架"
    animation = rig.animation_data
    if not animation or animation.action != props.mmd_record_action:
        return "当前动作已更换，请选回烘焙动作"
    if getattr(getattr(animation, "action_slot", None), "identifier", "") != props.mmd_record_slot:
        return "当前动作槽已更换，请选回烘焙时的动作槽"
    if _mmd_frames(props) != (props.mmd_record_start, props.mmd_record_end):
        return "帧范围已变化，请改回烘焙时的范围或重新烘焙"
    if getattr(props.mmd_record_root.mmd_root, "is_built", False):
        return _mmd_cache_problem(context.scene, *_mmd_frames(props))
    return ""


def _verify_mmd_bake(context):
    props = context.scene.cloth_distance_advisor
    props.mmd_bake_success = False
    problem = _mmd_record_problem(context)
    if problem:
        props.mmd_bake_report = f"[严重] 当前烘焙记录无法验证\n[处理] {problem}"
        return False
    try:
        names = json.loads(props.mmd_baked_bones)
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ValueError
    except ValueError:
        props.mmd_bake_report = "[严重] 骨骼记录无效\n[处理] 请重新烘焙所选骨骼"
        return False
    start, end = _mmd_frames(props)
    curves, keys, keyed = _count_bone_keys(props.mmd_record_armature, names, start, end)
    missing = [name for name in names if name not in keyed]
    if missing:
        props.mmd_bake_report = (
            f"[严重] {len(missing)} 根骨骼的逐帧变换键不完整：{'、'.join(missing[:5])}\n"
            "[处理] 保持物理开启，检查动作槽与曲线后重新烘焙")
        return False
    props.mmd_bake_success = True
    props.mmd_physics_needs_disable = bool(getattr(props.mmd_record_root.mmd_root, "is_built", False))
    props.mmd_bake_report = (
        f"[通过] {start}–{end} 帧，{len(names)} 根骨骼，{curves} 条变换曲线，{keys} 个关键帧点\n"
        + ("[警告] 关闭物理影响整个模型，包括未烘焙的部位\n[处理] 先保存副本并检查动作播放效果"
           if props.mmd_physics_needs_disable else "[提示] 当前模型的 MMD 动态物理已关闭"))
    return True


def _run_mmd_rig_operator(context, operation):
    """MMD Tools resolves the root from the selected object, then changes mode internally."""
    if context.mode not in {'OBJECT', 'POSE'}:
        raise RuntimeError("请回到物体模式或姿态模式")
    active = context.active_object
    layer = context.view_layer
    selected = {o.name for o in context.selected_objects}
    pose_mode = context.mode == 'POSE'
    pose_bones = {bone.name for bone in context.selected_pose_bones} if pose_mode else set()
    frame, subframe = context.scene.frame_current, context.scene.frame_subframe
    try:
        # Overriding active_object with the empty Root would also override
        # the armature selected by MMD Tools when it enters Edit mode.
        if pose_mode:
            bpy.ops.object.mode_set(mode='OBJECT')
        return operation('EXEC_DEFAULT')
    finally:
        if context.mode != 'OBJECT' and bpy.ops.object.mode_set.poll():
            bpy.ops.object.mode_set(mode='OBJECT')
        for obj in context.selected_objects:
            if obj.name not in selected:
                obj.select_set(False)
        for name in selected:
            obj = layer.objects.get(name)
            if obj is not None and obj.visible_get():
                obj.select_set(True)
        if active and active.name in layer.objects and active.visible_get():
            layer.objects.active = active
            if pose_mode and bpy.ops.object.mode_set.poll():
                bpy.ops.object.mode_set(mode='POSE')
                for bone in active.pose.bones:
                    target = bone if hasattr(bone, "select") else bone.bone
                    target.select = bone.name in pose_bones
        if (context.scene.frame_current, context.scene.frame_subframe) != (frame, subframe):
            context.scene.frame_set(frame, subframe=subframe)


class CDA_OT_mmd_enable_physics(Operator):
    bl_idname = "cloth_distance.mmd_enable_physics"
    bl_label = "开启/构建 MMD 物理"
    bl_description = "调用 MMD Tools 的 Build Physics；如果已经开启则只进行状态确认"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        root = _mmd_root_object(context.active_object)
        if root is None:
            props.mmd_bake_report = "[严重] 当前对象不属于可识别的 MMD 模型\n[处理] 请选择该模型的骨架或 MMD Root"
            self.report({'ERROR'}, "未找到 MMD 模型根对象")
            return {'CANCELLED'}
        if getattr(root.mmd_root, "is_built", False):
            props.mmd_bake_report = "[通过] MMD 物理已经开启\n[下一步] 从起始帧播放，确认头发会正常运动"
            return {'FINISHED'}
        try:
            result = _run_mmd_rig_operator(context, bpy.ops.mmd_tools.build_rig)
        except (AttributeError, RuntimeError) as exc:
            props.mmd_bake_report = f"[严重] 无法调用 MMD Tools：{exc}\n[处理] 请先在偏好设置中启用 MMD Tools"
            return {'CANCELLED'}
        if 'FINISHED' not in result or not getattr(root.mmd_root, "is_built", False):
            self.report({'ERROR'}, "MMD Tools 未能构建物理")
            return {'CANCELLED'}
        _forget_mmd_bake(props)
        props.mmd_bake_report = "[通过] 已开启 MMD 物理\n[下一步] 从起始帧播放，确认头发会动后再烘焙"
        self.report({'INFO'}, "MMD 物理已开启")
        return {'FINISHED'}


def _apply_mmd_world_settings(scene, props):
    world = scene.rigidbody_world
    if world is None:
        raise ValueError("场景中尚未建立刚体世界，请先开启 MMD 物理")
    if world.point_cache.is_baked:
        raise ValueError("刚体世界已有烘焙；请先清除刚体烘焙再修改解算设置")
    if world.point_cache.is_baking or world.point_cache.use_external:
        raise ValueError("刚体世界正在烘焙或使用外部缓存，请先停止或断开外部缓存")
    if props.mmd_frame_end < 1 or props.mmd_frame_start > props.mmd_frame_end:
        raise ValueError("请检查刚体帧范围，结束帧至少为 1 且不能早于开始帧")
    world.substeps_per_frame = props.mmd_substeps
    world.solver_iterations = props.mmd_iterations
    if hasattr(world, "time_scale"):
        world.time_scale = props.mmd_time_scale
    world.point_cache.frame_start = min(props.mmd_frame_start, props.mmd_frame_end)
    world.point_cache.frame_end = max(props.mmd_frame_start, props.mmd_frame_end)
    return world


class CDA_OT_mmd_apply_world_settings(Operator):
    bl_idname = "cloth_distance.mmd_apply_world_settings"
    bl_label = "应用刚体解算设置"
    bl_description = "把子步数、迭代次数、时间缩放和帧范围写入 Blender Rigid Body World"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene.rigidbody_world is not None

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        try:
            _apply_mmd_world_settings(context.scene, props)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props.mmd_bake_report = (
            f"[通过] 已应用：子步 {props.mmd_substeps}，迭代 {props.mmd_iterations}，"
            f"时间缩放 {props.mmd_time_scale:.2f}\n[下一步] 短范围播放稳定后再烘焙刚体世界")
        return {'FINISHED'}


class CDA_OT_mmd_clear_world_bake(Operator):
    bl_idname = "cloth_distance.mmd_clear_world_bake"
    bl_label = "清除 MMD 刚体烘焙"
    bl_description = "清除整个刚体世界缓存，以便修改子步数、迭代次数、时间缩放或帧范围"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        world = context.scene.rigidbody_world
        return world is not None and world.point_cache.is_baked

    def invoke(self, context, event):
        return _confirm_change(self, context, event, "清除整个场景的刚体烘焙？",
                               "所有模型的刚体世界缓存都会清除，已写入的骨骼关键帧会保留。")

    def execute(self, context):
        try:
            result = bpy.ops.mmd_tools.ptcache_rigid_body_delete_bake('EXEC_DEFAULT')
        except (AttributeError, RuntimeError) as exc:
            self.report({'ERROR'}, f"无法清除刚体烘焙：{exc}")
            return {'CANCELLED'}
        if 'FINISHED' not in result or context.scene.rigidbody_world.point_cache.is_baked:
            self.report({'ERROR'}, "MMD Tools 未能清除刚体烘焙")
            return {'CANCELLED'}
        _forget_mmd_bake(context.scene.cloth_distance_advisor)
        context.scene.cloth_distance_advisor.mmd_bake_report = "[通过] 已清除 MMD 刚体世界烘焙"
        return {'FINISHED'}


class CDA_OT_mmd_bake_world(Operator):
    bl_idname = "cloth_distance.mmd_bake_world"
    bl_label = "烘焙 MMD 刚体世界"
    bl_description = "逐帧计算当前场景的刚体，只锁定刚体缓存。暂时跳过未烘焙的普通布料，不写骨骼关键帧。Esc 取消"
    bl_options = {'REGISTER', 'BLOCKING'}
    _timer = None
    _running = False

    @classmethod
    def poll(cls, context):
        world = context.scene.rigidbody_world
        return bool(world and not world.point_cache.is_baked and not world.point_cache.is_baking)

    def _prepare(self, context):
        scene = context.scene
        world = scene.rigidbody_world
        props = scene.cloth_distance_advisor
        if not world.enabled or not world.collection or not any(
                o.rigid_body and o.rigid_body.type == 'ACTIVE' for o in world.collection.all_objects):
            raise ValueError("刚体世界未启用或缺少动态刚体，请先构建 MMD 物理并确认角色会动")
        if world.point_cache.use_external:
            raise ValueError("请先断开刚体世界的外部缓存")
        if context.screen and context.screen.is_animation_playing:
            raise ValueError("请先暂停播放，再烘焙刚体")
        self._scene = scene
        self._previous = (scene.frame_current, scene.frame_subframe)
        self._paused = []
        self._running = True
        self._start, self._end = _mmd_frames(props)
        self._next = self._start
        _apply_mmd_world_settings(scene, props)
        _forget_mmd_bake(props)
        # Calling ptcache.bake with a scene point cache can lock *all* simulations.
        # Evaluate the time range and then commit only this world's point cache.
        for obj in scene.objects:
            if obj.type != 'MESH' or not obj.is_editable or obj.rigid_body:
                continue
            for mod in obj.modifiers:
                if mod.type != 'CLOTH' or not mod.show_viewport:
                    continue
                cache = mod.point_cache
                if cache.is_baking:
                    raise ValueError(f"{obj.name} 正在烘焙，请等待完成")
                if not cache.is_baked and not cache.use_external and not mod.is_property_readonly("show_viewport"):
                    self._paused.append(mod)
                    mod.show_viewport = False
        context.window_manager.progress_begin(0, self._end - self._start + 1)
        props.mmd_bake_report = "[计算中] 只烘焙刚体，按 Esc 可取消"

    def _step(self, context):
        scene = self._scene
        cache = scene.rigidbody_world.point_cache
        if (cache.is_baked or cache.is_baking or
                (cache.frame_start, cache.frame_end) != (self._start, self._end)):
            raise RuntimeError("刚体缓存状态或帧范围发生变化")
        scene.frame_set(self._next)
        context.window_manager.progress_update(self._next - self._start + 1)
        self._next += 1
        if self._next <= self._end:
            return False
        if cache.is_outdated or not cache.info or cache.info.lstrip().startswith("0 "):
            raise RuntimeError("没有有效的刚体缓存，请检查刚体世界、开始帧和模型物理")
        with context.temp_override(scene=scene, point_cache=cache):
            result = bpy.ops.ptcache.bake_from_cache('EXEC_DEFAULT')
        if 'FINISHED' not in result or not cache.is_baked:
            raise RuntimeError("刚体缓存尚未锁定，请检查刚体世界")
        return True

    def _finish(self, context, reason=""):
        if not self._running:
            if reason:
                self.report({'WARNING'}, reason)
            return {'CANCELLED'}
        self._running = False
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        context.window_manager.progress_end()
        failures = 0
        for mod in self._paused:
            try:
                mod.show_viewport = True
            except (ReferenceError, RuntimeError, AttributeError):
                failures += 1
        try:
            self._scene.frame_set(self._previous[0], subframe=self._previous[1])
            props = self._scene.cloth_distance_advisor
        except (ReferenceError, RuntimeError, AttributeError):
            self.report({'WARNING'}, "场景发生变化，请核对时间轴和布料修改器")
            return {'CANCELLED'}
        if failures:
            self.report({'WARNING'}, f"有 {failures} 个修改器已改变，请检查布料显示状态")
        if reason:
            props.mmd_bake_report = f"[提示] {reason}\n[处理] 核对刚体设置后可以重试"
            self.report({'WARNING'}, reason)
            return {'CANCELLED'}
        props.mmd_bake_report = (
            f"[通过] 刚体世界已烘焙 {self._start}–{self._end} 帧，已恢复 {len(self._paused)} 个布料修改器\n"
            "[下一步] 验证角色动作，需要转为关键帧时再选骨骼")
        self.report({'INFO'}, f"已单独烘焙刚体世界 {self._start}–{self._end} 帧")
        return {'FINISHED'}

    def execute(self, context):
        try:
            self._prepare(context)
            while not self._step(context):
                pass
        except Exception as exc:
            return self._finish(context, str(exc) or type(exc).__name__)
        return self._finish(context)

    def invoke(self, context, event):
        if bpy.app.background or context.window is None:
            return self.execute(context)
        try:
            self._prepare(context)
            self._timer = context.window_manager.event_timer_add(0.015, window=context.window)
            context.window_manager.modal_handler_add(self)
        except Exception as exc:
            return self._finish(context, str(exc) or type(exc).__name__)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' or context.scene != self._scene:
            return self._finish(context, "已停止计算，未锁定新的刚体烘焙")
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        try:
            if not self._step(context):
                return {'RUNNING_MODAL'}
        except Exception as exc:
            return self._finish(context, str(exc) or type(exc).__name__)
        return self._finish(context)

    def cancel(self, context):
        self._finish(context, "刚体烘焙已取消")


class CDA_OT_mmd_bake_selected_bones(Operator):
    bl_idname = "cloth_distance.mmd_bake_selected_bones"
    bl_label = "烘焙选中骨骼物理结果"
    bl_description = "请先烘焙刚体缓存。保留原动作，在新动作中逐帧写入当前骨架所选骨骼的视觉变换，完成后点击检查烘焙结果"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and context.active_object.type == 'ARMATURE'
                and context.mode == 'POSE' and bool(context.selected_pose_bones))

    def execute(self, context):
        armature = context.active_object
        props = context.scene.cloth_distance_advisor
        root = _mmd_root_object(armature)
        if root is None:
            self.report({'ERROR'}, "当前骨架不属于可识别的 MMD 模型")
            return {'CANCELLED'}
        if not getattr(root.mmd_root, "is_built", False):
            self.report({'ERROR'}, "MMD 物理尚未开启；请先点击“开启/构建 MMD 物理”")
            return {'CANCELLED'}
        start, end = _mmd_frames(props)
        problem = _mmd_cache_problem(context.scene, start, end)
        if start < 0 or end < 1 or end > 300000:
            problem = "骨骼烘焙起始帧不能小于 0，结束帧应为 1–300000"
        if any(bone.id_data != armature for bone in context.selected_pose_bones):
            problem = "一次只能烘焙当前骨架，请取消选择其他骨架的骨骼"
        if armature.animation_data and armature.animation_data.use_tweak_mode:
            problem = "请退出 NLA 调整模式后再烘焙"
        if problem:
            self.report({'ERROR'}, problem)
            return {'CANCELLED'}
        selected_names = [bone.name for bone in context.selected_pose_bones]
        _forget_mmd_bake(props)
        scene = context.scene
        frame, subframe = scene.frame_current, scene.frame_subframe
        had_animation = armature.animation_data is not None
        animation_data = armature.animation_data_create()
        source_action = animation_data.action
        source_slot = getattr(animation_data, "action_slot", None)
        orig_blend_type = animation_data.action_blend_type
        baked_action = None
        was_fake_user = bool(source_action and source_action.use_fake_user)
        try:
            if source_action is not None:
                baked_action = source_action.copy()
                baked_action.name = f"{source_action.name}_MMD_Selected_Bake"
                baked_action.use_fake_user = False
                animation_data.action = baked_action
                if source_slot is not None:
                    animation_data.action_slot = baked_action.slots[source_slot.identifier]
            result = bpy.ops.nla.bake(
                frame_start=start, frame_end=end, step=1,
                only_selected=True, visual_keying=True,
                clear_constraints=False, clear_parents=False,
                use_current_action=source_action is not None, clean_curves=False,
                bake_types={'POSE'}, channel_types={'LOCATION', 'ROTATION', 'SCALE'})
            if source_action is None:
                baked_action = animation_data.action
            if 'FINISHED' not in result or not baked_action or animation_data.action != baked_action:
                raise RuntimeError("Blender 未能在目标动作中完成烘焙")
            curves, keys, keyed = _count_bone_keys(armature, selected_names, start, end)
            if set(selected_names) != keyed:
                raise RuntimeError("选中骨骼的逐帧位置、旋转或缩放关键帧不完整")
            if source_action and not source_action.users and not source_action.library:
                source_action.use_fake_user = True
            props.mmd_record_root = root
            props.mmd_record_armature = armature
            props.mmd_record_action = baked_action
            props.mmd_record_slot = getattr(getattr(animation_data, "action_slot", None), "identifier", "")
            props.mmd_record_start, props.mmd_record_end = start, end
            props.mmd_baked_action = baked_action.name
            props.mmd_baked_bones = json.dumps(selected_names, ensure_ascii=False)
            props.mmd_physics_needs_disable = True
            props.mmd_bake_report = (
                f"[结果] 动作：{baked_action.name}\n"
                f"[结果] 骨骼 {len(selected_names)} 根，变换曲线 {curves} 条，关键帧点 {keys} 个\n"
                "[处理] 点击“检查烘焙结果”，确认播放效果后再关闭物理")
        except Exception as exc:
            _forget_mmd_bake(props)
            if source_action is None:
                baked_action = animation_data.action
            animation_data.action = source_action
            if source_slot is not None:
                animation_data.action_slot = source_slot
            animation_data.action_blend_type = orig_blend_type
            if source_action and not was_fake_user and source_action.use_fake_user:
                source_action.use_fake_user = False
            if baked_action and baked_action != source_action and not baked_action.users:
                bpy.data.actions.remove(baked_action)
            if not had_animation:
                armature.animation_data_clear()
            props.mmd_bake_report = f"[严重] 选中骨骼烘焙失败：{exc}\n[处理] 已恢复原动作，请检查动作槽和骨骼后重试"
            self.report({'ERROR'}, f"烘焙失败，已恢复原动作：{exc}")
            return {'CANCELLED'}
        finally:
            scene.frame_set(frame, subframe=subframe)
        self.report({'INFO'}, f"已烘焙 {len(selected_names)} 根选中骨骼")
        return {'FINISHED'}


class CDA_OT_mmd_check_selected_bake(Operator):
    bl_idname = "cloth_distance.mmd_check_selected_bake"
    bl_label = "检查烘焙结果"
    bl_description = "只读核对当前模型、动作、动作槽和逐帧变换关键帧，不修改骨架。检查通过后请先播放确认"

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'ARMATURE'

    def execute(self, context):
        if not _verify_mmd_bake(context):
            self.report({'WARNING'}, "验证未通过，请查看下方报告并保持物理开启")
        return {'FINISHED'}


class CDA_OT_mmd_disable_physics(Operator):
    bl_idname = "cloth_distance.mmd_disable_physics"
    bl_label = "确认并关闭 MMD 物理"
    bl_description = "调用 MMD Tools 的 Clean Physics，关闭整个模型的动态刚体；请先确认选中骨骼关键帧已经通过检查"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        props = getattr(context.scene, "cloth_distance_advisor", None)
        return bool(props and props.mmd_bake_success and not _mmd_record_problem(context)
                    and getattr(props.mmd_record_root.mmd_root, "is_built", False))

    def invoke(self, context, event):
        root = context.scene.cloth_distance_advisor.mmd_record_root
        return _confirm_change(self, context, event, f"关闭「{root.name}」整个模型的物理？",
                               "未烘焙部位也会停止动态模拟。请先保存副本，并检查烘焙后的动作。")

    def execute(self, context):
        props = context.scene.cloth_distance_advisor
        if not props.mmd_bake_success or not _verify_mmd_bake(context):
            self.report({'ERROR'}, "模型、动作或关键帧验证失败，未关闭物理。请先检查烘焙结果")
            return {'CANCELLED'}
        root = props.mmd_record_root
        if not getattr(root.mmd_root, "is_built", False):
            props.mmd_physics_needs_disable = False
            self.report({'INFO'}, "MMD 物理已经处于关闭状态")
            return {'FINISHED'}
        try:
            result = _run_mmd_rig_operator(context, bpy.ops.mmd_tools.clean_rig)
        except (AttributeError, RuntimeError) as exc:
            self.report({'ERROR'}, f"无法关闭 MMD 物理：{exc}")
            return {'CANCELLED'}
        if 'FINISHED' not in result or getattr(root.mmd_root, "is_built", False):
            self.report({'ERROR'}, "MMD Tools 未能关闭物理")
            return {'CANCELLED'}
        props.mmd_bake_success = False
        props.mmd_physics_needs_disable = False
        props.mmd_bake_report = ("[通过] 已关闭 MMD 动态物理\n"
                                 "[下一步] 播放检查头发仍由关键帧正常运动，再开始 Cloth 模拟")
        return {'FINISHED'}


class CDA_PT_panel(Panel):
    bl_label = "布料助手"
    bl_idname = "CDA_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.prop(props, "ui_mode", expand=True)
        if props.ui_mode == 'SIMPLE':
            layout.label(text="仅显示常用功能；专业模式可查看全部参数", icon='INFO')


class CDA_PT_detection_mode(Panel):
    bl_options = {'DEFAULT_CLOSED'}
    bl_label = "检测与修复建议"
    bl_idname = "CDA_PT_detection_mode"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 0

    @classmethod
    def poll(cls, context):
        return _detect_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = context.active_object

        scale = layout.box()
        scale.label(text="模型尺寸记录（只读）", icon='FULLSCREEN_ENTER')
        if obj is None or obj.type != 'MESH':
            scale.label(text="请选择衣服网格", icon='INFO')
        else:
            reference = float(obj.get(SCALE_REFERENCE_KEY, 0.0))
            factor = float(obj.get(SCALE_FACTOR_KEY, 0.0))
            legacy = int(obj.get(SCALE_MEASURE_VERSION_KEY, 0)) != SCALE_MEASURE_VERSION
            if reference <= 0.0 or factor <= 0.0:
                scale.label(text="尚未记录尺寸；请到极速、基础或专业模式校准", icon='ERROR')
            elif legacy:
                scale.label(text="旧尺寸记录可能受网格细分影响，请重新分析修正", icon='ERROR')
            else:
                relative = _scale_measure(obj) / reference
                scale.label(text=f"已记录绝对倍率：{factor:.4g} 倍", icon='CHECKMARK')
                if abs(relative - 1.0) > 0.02:
                    scale.label(text=f"网格尺寸已变为上次的 {relative:.4g} 倍，请重新适配", icon='ERROR')
                else:
                    scale.label(text="当前网格尺寸与记录一致", icon='CHECKMARK')

        diagnose = layout.box()
        diagnose.label(text="1. 模拟问题诊断", icon='VIEWZOOM')
        diagnose.label(text="选择带 Cloth 的布料作为活动对象")
        diagnose.prop(props, "diagnose_symptom")
        diagnose.operator("cloth_distance.diagnose_symptom", icon='CHECKMARK')
        report = diagnose.box()
        _draw_report(report, props.diagnose_report, show_passes=True)
        fix = diagnose.box()
        fix.label(text="快速修正（可撤销）", icon='TOOL_SETTINGS')
        fix.label(text=DIAGNOSE_FIX_LABELS[props.diagnose_symptom], icon='INFO')
        fix.operator("cloth_distance.apply_diagnose_fix", icon='MODIFIER')
        fix.label(text="不会改网格/权重；修改后请清除缓存")

        penetration = layout.box()
        penetration.label(text="2. 逐帧疑似穿模检测（可选）", icon='MOD_PHYSICS')
        penetration.label(text="先选碰撞体，最后选择布料为活动对象")
        if obj is None or obj.type != 'MESH':
            penetration.label(text="当前未选择网格对象", icon='INFO')
        else:
            penetration.label(text=f"活动布料：{obj.name}")
            colliders = [item for item in context.selected_objects
                         if item.type == 'MESH' and item != obj]
            penetration.label(text=f"同时选中碰撞体：{len(colliders)} 个")
        penetration.prop(props, "penetration_level", expand=True)
        row = penetration.row(align=True)
        row.prop(props, "test_frame_start", text="开始")
        row.prop(props, "test_frame_end", text="结束")
        penetration.prop(props, "penetration_tolerance")
        level_text = {
            'QUICK': "快速：约每 10 帧、抽样 1/4 顶点",
            'STANDARD': "标准：约每 5 帧、抽样 1/2 顶点",
            'PRECISE': "精细：逐帧逐顶点检查（超密网格有安全上限）",
        }[props.penetration_level]
        penetration.label(text=level_text, icon='INFO')
        penetration.label(text="分帧运行，可按 Esc 取消；长范围和超密网格会自动限量")
        penetration.operator("cloth_distance.detect_penetration", icon='PLAY')
        penetration.label(text=props.penetration_status)

        result = layout.box()
        result.label(text="3. 检测结果", icon='INFO')
        _draw_report(result, props.penetration_report, show_passes=True)
        actions = result.row(align=True)
        actions.enabled = props.penetration_worst_count > 0
        actions.operator("cloth_distance.jump_penetration_frame")
        actions.operator("cloth_distance.show_penetration_solutions", text="解决方法", icon='QUESTION')
        group_action = result.row()
        group_action.enabled = bool(props.penetration_worst_count and props.penetration_mesh_signature)
        group_action.operator("cloth_distance.create_penetration_group")
        result.label(text="跳转最严重帧后会自动弹出处理建议", icon='INFO')
        result.label(text="检测只读：不会改参数、网格或缓存")


class CDA_PT_quick_start(Panel):
    bl_label = "快捷入口（可随时使用）"
    bl_idname = "CDA_PT_quick_start"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 0
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = context.active_object
        layout.label(text="这里不是流程步骤，可按需要随时使用", icon='INFO')
        if obj is None or obj.type != 'MESH':
            layout.label(text="请选择一个网格对象", icon='INFO')
            return
        layout.label(text=f"当前对象：{obj.name}")
        cloth = _find_cloth(obj)
        layout.label(text="状态：已添加 Cloth" if cloth else "状态：尚未添加 Cloth",
                     icon='CHECKMARK' if cloth else 'INFO')
        layout.operator("cloth_distance.analyze_and_apply", text="应用整套预设和距离", icon='MOD_CLOTH')
        layout.operator("cloth_distance.full_check", text="烘焙前汇总检查", icon='CHECKMARK')
        if props.analysis_source:
            if _analysis_is_current(props, obj):
                layout.label(text=f"分析对象：{obj.name}，应用时复核", icon='INFO')
            else:
                layout.label(text="距离结果已过期，请重新分析", icon='ERROR')
        if obj and obj.type == 'MESH' and _CA_PREVIEW in obj.data:
            layout.label(text=f"颜色预览：{obj.name}")
            layout.operator("cloth_distance.clear_color_preview", icon='TRASH')


class CDA_PT_scale_adaptation(Panel):
    bl_label = "模型尺寸适配（首次或缩放后）"
    bl_idname = "CDA_PT_scale_adaptation"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 2
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        _draw_scale_adaptation(self.layout, context)


class CDA_PT_simulation_setup(Panel):
    bl_label = "模拟用途与环境"
    bl_idname = "CDA_PT_simulation_setup"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 1
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        _draw_simulation_setup(self.layout, context)


class CDA_PT_analysis(Panel):
    bl_label = "03  网格分析与距离推荐"
    bl_idname = "CDA_PT_analysis"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 5
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        _draw_cloth_preset(layout, context, professional=_professional_ui(context))
        layout.operator("cloth_distance.analyze", icon='DRIVER_DISTANCE')
        box = layout.box()
        box.label(text=f"顶点 {props.measured_count}  |  边 {props.measured_edges}" + ("  |  仅选择" if props.used_selection else ""))
        if props.analysis_source:
            box.label(text=f"分析来源：{props.analysis_source.name}")
            if not _analysis_is_current(props, context.active_object):
                box.alert = True
                box.label(text="结果已过期，应用前必须重新分析", icon='ERROR')
        if props.measured_count >= 2:
            box.label(text="第10百分位：" + _display_length(context.scene, props.edge_p10))
            box.label(text="推荐以第10百分位为基准", icon='INFO')
            if _professional_ui(context):
                box.label(text="最近顶点：" + _display_length(context.scene, props.nearest_distance))
                box.label(text="最短边：" + _display_length(context.scene, props.min_edge_length))
                box.label(text="边长中位数：" + _display_length(context.scene, props.edge_median))
        if _professional_ui(context):
            layout.prop(props, "self_factor")
            layout.prop(props, "object_factor")
        layout.prop(props, "recommended_self")
        layout.prop(props, "recommended_object")
        if _professional_ui(context):
            layout.prop(props, "add_cloth_if_missing")
        layout.operator("cloth_distance.apply", icon='MOD_CLOTH')
        if props.nearest_distance <= 1e-9 and props.measured_count >= 2:
            warning = layout.box()
            warning.alert = True
            warning.label(text="发现重合顶点，结果可能失真", icon='ERROR')
        advice = layout.box()
        advice.label(text="解决建议", icon='INFO')
        _draw_report(advice, props.analysis_advice, show_passes=True)


class CDA_PT_health(Panel):
    bl_label = "10  布料模拟体检"
    bl_idname = "CDA_PT_health"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 12
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.operator("cloth_distance.health_check", icon='CHECKMARK')
        summary = layout.row(align=True)
        summary.label(text=f"严重 {props.health_errors}", icon='ERROR')
        summary.label(text=f"警告 {props.health_warnings}", icon='INFO')
        summary.label(text=f"通过 {props.health_passes}", icon='CHECKMARK')
        if _professional_ui(context):
            layout.prop(props, "show_passed_checks")
        report = layout.box()
        report.label(text="检查结果与对应处理方法", icon='INFO')
        _draw_report(report, props.health_report, props.show_passed_checks)


class CDA_PT_density(Panel):
    bl_label = "04  网格密度可视化（可选）"
    bl_idname = "CDA_PT_density"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 6
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        layout.operator("cloth_distance.visualize_density")
        legend = layout.box()
        legend.label(text="红色：网格较密")
        legend.label(text="绿色：密度适中")
        legend.label(text="蓝色：网格较疏")
        if CDA_OT_clear_color_preview.poll(context):
            layout.operator("cloth_distance.clear_color_preview", icon='TRASH')
        if context.active_object and context.active_object.mode != 'OBJECT':
            layout.label(text="请切换到物体模式后显示", icon='INFO')


class CDA_PT_cleanup(Panel):
    bl_label = "01  网格清理"
    bl_idname = "CDA_PT_cleanup"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 3
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        seam = layout.box()
        seam.label(text="1. 先检查潜在裂缝（无需 Cloth）", icon='VIEWZOOM')
        seam.label(text="在原始默认状态检查，只标记、不直接合并")
        seam.prop(props, "merge_distance", text="候选搜索基础距离")
        seam.operator("cloth_distance.check_potential_seams", icon='CHECKMARK')
        seam.label(text=f"候选接缝：{props.seam_pair_count}  |  候选顶点：{props.seam_candidate_count}")
        if props.seam_recommended_distance > 0.0:
            seam.prop(props, "seam_recommended_distance")
        _draw_report(seam, props.seam_report, show_passes=True)
        row = seam.row(align=True)
        row.enabled = props.seam_candidate_count > 0
        row.operator("cloth_distance.show_seam_candidates", icon='VERTEXSEL')
        row.operator("cloth_distance.merge_seam_candidates", icon='AUTOMERGE_ON')
        seam.label(text="查看候选点后，只保留要合并的成对选点", icon='INFO')

        merge = layout.box()
        merge.label(text="2. 普通重合点清理（按需）", icon='AUTOMERGE_ON')
        merge.prop(props, "merge_distance", text="普通合并距离")
        merge.operator("cloth_distance.merge_by_distance", icon='AUTOMERGE_ON')
        merge.label(text="编辑模式仅处理选中顶点", icon='INFO')
        layout.label(text="完成后到第03步分析距离并添加 Cloth", icon='FORWARD')


class CDA_PT_decorations(Panel):
    bl_label = "02  装饰物处理（可选）"
    bl_idname = "CDA_PT_decorations"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 4
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor

        scan = layout.box()
        scan.label(text="独立纽扣/绣球/刺绣网格块", icon='OUTLINER_OB_MESH')
        row = scan.row(align=True)
        row.prop(props, "decoration_size_ratio")
        row.prop(props, "decoration_vertex_ratio")
        scan.operator("cloth_distance.scan_decorations", icon='VIEWZOOM')
        scan.label(text=f"候选块：{props.decoration_component_count}  |  顶点：{props.decoration_vertex_count}")
        if context.active_object and context.active_object.type == 'MESH' and _preview_attribute(context.active_object.data, 'DECORATION'):
            scan.label(text="当前：红色候选装饰，蓝色衣服主体", icon='COLOR')
        _draw_report(scan, props.decoration_report, show_passes=True)
        scan.prop(props, "ignore_decoration_candidates")
        scan.operator("cloth_distance.separate_decoration_candidates", icon='UNLINKED')
        scan.label(text="先确认红色区域没有误选衣片，再执行分离", icon='INFO')

        manual = layout.box()
        manual.alert = context.mode == 'EDIT_MESH'
        manual.label(text="已与衣服焊接的装饰", icon='EDITMODE_HLT')
        manual.operator("cloth_distance.separate_selected_decoration", icon='UNLINKED')
        manual.label(text="编辑模式手动选面；分离后必须检查衣服孔洞", icon='ERROR')

        bind = layout.box()
        bind.label(text="已有独立装饰：Surface Deform 跟随")
        bind.prop(props, "decoration_source")
        bind.operator("cloth_distance.bind_decoration_surface", icon='MOD_MESHDEFORM')
        bind.label(text="活动对象应为装饰，“跟随衣服”应为 Cloth 衣服")


class CDA_PT_cache(Panel):
    bl_label = "11  测试范围与烘焙"
    bl_idname = "CDA_PT_cache"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 13
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.prop(props, "cache_storage", expand=True)
        if props.cache_storage == 'DISK':
            _draw_disk_cache(layout, props)
        row = layout.row(align=True)
        row.prop(props, "test_frame_start")
        row.prop(props, "test_frame_end")
        if _layer_managed(context.active_object):
            layout.label(text=f"分层衣服，{_LAYER_GUIDE}统一烘焙和清除", icon='INFO')
            return
        layout.operator("cloth_distance.set_test_range")
        cloth = _find_cloth(context.active_object) if context.active_object else None
        if cloth:
            cache = cloth.point_cache
            status = "已烘焙" if cache.is_baked else ("正在烘焙" if cache.is_baking else "未烘焙")
            layout.label(text=f"缓存：{cache.frame_start}–{cache.frame_end}  |  {status}")
            if cache.info:
                layout.label(text=cache.info, icon='INFO')
        else:
            layout.label(text="活动物体没有布料修改器", icon='INFO')
        row = layout.row(align=True)
        row.operator("cloth_distance.bake", text="按测试范围烘焙")
        row.operator("cloth_distance.clear_bake", text="清除烘焙", icon='TRASH')


class CDA_PT_mmd_selected_bake(Panel):
    bl_label = "12  MMD 选中骨骼物理烘焙（可选）"
    bl_idname = "CDA_PT_mmd_selected_bake"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 14
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = context.active_object
        root = _mmd_root_object(obj)
        physics_on = bool(root and getattr(root.mmd_root, "is_built", False))

        setup = layout.box()
        setup.label(text="1. 开启并确认 MMD 物理", icon='PHYSICS')
        if root is None:
            setup.label(text="请选择 MMD 模型骨架或 Root", icon='INFO')
        else:
            setup.label(text="状态：MMD 物理已开启" if physics_on else "状态：MMD 物理未开启",
                        icon='CHECKMARK' if physics_on else 'INFO')
        setup.operator("cloth_distance.mmd_enable_physics")
        setup.label(text="开启后先从起始帧播放，确认头发确实会动")

        cache = layout.box()
        cache.label(text="2. 准备刚体计算", icon='TIME')
        world = context.scene.rigidbody_world
        baked = bool(world and world.point_cache.is_baked)
        settings = cache.column()
        settings.enabled = not baked
        settings.prop(props, "mmd_rigid_quality")
        row = settings.row(align=True)
        row.prop(props, "mmd_substeps")
        row.prop(props, "mmd_iterations")
        settings.prop(props, "mmd_time_scale")
        row = settings.row(align=True)
        row.prop(props, "mmd_frame_start")
        row.prop(props, "mmd_frame_end")
        row = cache.row(align=True)
        row.operator("cloth_distance.mmd_apply_world_settings", text="应用设置")
        row.operator("cloth_distance.mmd_clear_world_bake", text="清除烘焙", icon='TRASH')
        bake_world = cache.row()
        bake_world.enabled = not baked
        bake_world.operator("cloth_distance.mmd_bake_world")
        if baked:
            cache.label(text="刚体世界已烘焙；修改设置前请先清除", icon='INFO')
        cache.label(text="只锁定刚体缓存，保留已有布料烘焙")
        cache.label(text="计算时暂时跳过普通布料，Esc 可取消", icon='INFO')

        bake = layout.box()
        bake.label(text="3. 只记录选中的头发等骨骼", icon='BONE_DATA')
        if obj and obj.type == 'ARMATURE' and context.mode == 'POSE':
            bake.label(text=f"已选择骨骼：{len(context.selected_pose_bones or [])} 根")
        else:
            bake.label(text="请选择骨架 → 姿态模式 → 选择完整头发骨链", icon='INFO')
        run = bake.row()
        cache_problem = _mmd_cache_problem(context.scene, *_mmd_frames(props))
        if cache_problem:
            bake.label(text=cache_problem, icon='INFO')
        run.enabled = bool(physics_on and not cache_problem and obj and obj.type == 'ARMATURE' and context.mode == 'POSE'
                           and context.selected_pose_bones)
        run.operator("cloth_distance.mmd_bake_selected_bones", icon='REC')
        bake.label(text="保留原动作，只在新动作中写入所选骨骼变换")

        verify = layout.box()
        verify.label(text="4. 检查并关闭动态物理", icon='CHECKMARK')
        verify.operator("cloth_distance.mmd_check_selected_bake")
        issue = _mmd_record_problem(context) if props.mmd_record_armature else ""
        if issue:
            verify.label(text=issue, icon='ERROR')
        else:
            _draw_report(verify, props.mmd_bake_report, show_passes=True)
        if props.mmd_physics_needs_disable and not issue:
            warning = verify.box()
            warning.alert = True
            warning.label(text="关键帧已生成，但 MMD 物理仍开启", icon='ERROR')
            warning.label(text="不关闭可能造成双重驱动并影响后续 Cloth")
        close = verify.row()
        close.enabled = props.mmd_bake_success and not issue
        close.operator("cloth_distance.mmd_disable_physics", icon='X')
        verify.label(text="关闭后播放检查头发仍会动，再进行 Cloth 模拟")


class CDA_PT_colliders(Panel):
    bl_label = "06  碰撞体助手"
    bl_idname = "CDA_PT_colliders"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 8
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.prop(props, "collider_preset")
        layout.operator("cloth_distance.analyze_colliders", icon='DRIVER_DISTANCE')
        results = layout.box()
        results.label(text=f"已分析碰撞体：{props.collider_count}")
        results.prop(props, "collider_outer")
        results.prop(props, "collider_friction")
        if _professional_ui(context):
            results.prop(props, "collider_basis")
            results.prop(props, "collider_inner")
            results.prop(props, "collider_damping")
            results.prop(props, "collider_use_culling")
            results.prop(props, "collider_use_normal")
        advice = layout.box()
        advice.label(text="解决建议", icon='INFO')
        _draw_report(advice, props.collider_advice, show_passes=True)
        layout.operator("cloth_distance.apply_colliders", icon='MOD_PHYSICS')
        layout.label(text="修改碰撞体后需重新烘焙布料", icon='INFO')

        proxy = layout.box()
        proxy.label(text="缺损身体：代理碰撞体（可选）", icon='MESH_UVSPHERE')
        if _professional_ui(context):
            proxy.prop(props, "proxy_resolution")
            proxy.prop(props, "proxy_offset")
        row = proxy.row(align=True)
        row.operator("cloth_distance.create_collision_proxy", icon='MOD_REMESH')
        row.operator("cloth_distance.delete_collision_proxy", text="删除代理", icon='TRASH')
        source = context.active_object
        if source and source.type == 'MESH':
            current_proxies = _collision_proxies(context.scene, source)
            proxy.label(text=f"当前对象代理：{len(current_proxies)} 个")
            for item in current_proxies:
                follow = next((mod for mod in item.modifiers if mod.type == 'SURFACE_DEFORM'), None)
                if follow is None or not follow.is_bound or follow.target != source or item.parent != source:
                    warning = proxy.box()
                    warning.alert = True
                    warning.label(text=f"{item.name} 未完整绑定，请重新生成", icon='ERROR')
        proxy.label(text=props.proxy_status, icon='INFO')
        proxy.label(text="代理会跟随原对象骨骼/形变；生成后仍需检查线框", icon='INFO')


class CDA_PT_test_wind(Panel):
    bl_label = "07  静态风力测试（可选）"
    bl_idname = "CDA_PT_test_wind"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 9
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = context.active_object
        layout.label(text="角色无动作时，用风吹动裙摆检查碰撞", icon='FORCE_WIND')
        layout.prop(props, "wind_direction")
        layout.prop(props, "wind_strength")
        if _professional_ui(context):
            layout.prop(props, "wind_noise")
            layout.prop(props, "wind_flow")
        row = layout.row(align=True)
        row.operator("cloth_distance.add_test_wind", icon='FORCE_WIND')
        row.operator("cloth_distance.remove_test_wind", text="删除", icon='TRASH')
        if obj and obj.type == 'MESH':
            count = len(_test_winds(context.scene, obj))
            layout.label(text=f"当前对象测试风力：{count} 个")
        layout.label(text="建议先用短帧范围播放，确认无穿模后再烘焙", icon='INFO')


class CDA_PT_multilayer(Panel):
    bl_label = "09  多层服装模拟（进阶）"
    bl_idname = "CDA_PT_multilayer"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 11
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.operator("cloth_distance.show_multilayer_steps", text="查看操作步骤", icon='QUESTION')

        setup = layout.box()
        setup.label(text="1. 建立服装层级", icon='OUTLINER_COLLECTION')
        setup.prop(props, "garment_role")
        row = setup.row(align=True)
        row.operator("cloth_distance.assign_layer", text="加入该层")
        row.operator("cloth_distance.remove_layer", text="移除标记")

        objects = _layer_objects(context.scene)
        listing = layout.box()
        listing.label(text=f"2. 当前层级（{len(objects)} 个网格）")
        if objects:
            for obj in objects:
                role = obj.get(ROLE_KEY, '')
                layer = int(obj.get(LAYER_KEY, -1))
                label = LAYER_NAMES.get(role, (layer, f"第 {layer} 层", True))[1]
                cloth = _find_cloth(obj)
                status = "碰撞体" if not layer else ("待烘焙" if cloth else "缺少布料")
                if layer and cloth and cloth.point_cache.is_baked:
                    cache = cloth.point_cache
                    status = f"已烤 {cache.frame_start}–{cache.frame_end}"
                listing.label(text=f"{layer}  {label}：{obj.name}  [{status}]")
                if layer and cloth:
                    issue = _layer_cache_error(cloth, props)
                    if issue:
                        listing.label(text=issue, icon='ERROR')
        else:
            listing.label(text="尚未加入物体", icon='INFO')

        flow = layout.box()
        flow.label(text="当前自动烘焙路线（使用实际对象名称）", icon='SORTTIME')
        route = _multilayer_flow_lines(context.scene)
        if route:
            for line in route:
                flow.label(text=line)
        else:
            flow.label(text="加入层级后，这里会显示完整自动处理顺序", icon='INFO')

        check = layout.box()
        check.label(text="3. 检查初始状态")
        check.operator("cloth_distance.check_layers", icon='CHECKMARK')
        check.label(text=f"严重 {props.multilayer_errors}  |  警告 {props.multilayer_warnings}")
        check.label(text="问题后会紧跟对应处理方法", icon='INFO')
        _draw_report(check, props.multilayer_report, props.show_passed_checks)

        bake = layout.box()
        bake.label(text="4. 测试范围与逐层烘焙")
        bake.prop(props, "cache_storage", expand=True)
        if props.cache_storage == 'DISK':
            _draw_disk_cache(bake, props)
        row = bake.row(align=True)
        row.prop(props, "test_frame_start")
        row.prop(props, "test_frame_end")
        bake.operator("cloth_distance.bake_layers")
        bake.operator("cloth_distance.clear_layer_bakes", icon='TRASH')
        bake.label(text="顺序：身体 → 内层 → 中层 → 外层 → 大袖", icon='INFO')
        bake.label(text="每件只碰身体、前件和允许的场景碰撞体")
        bake.label(text="清除后恢复原集合与手动碰撞，保留身体层", icon='INFO')


class CDA_PT_weights(Panel):
    bl_label = "05  固定权重与检查"
    bl_idname = "CDA_PT_weights"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 7
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        if _professional_ui(context):
            recommend = layout.box()
            recommend.label(text="固定点推荐助手（先预览，再确认）", icon='LIGHT')
            recommend.prop(props, "pin_recommend_type")
            row = recommend.row(align=True)
            row.prop(props, "pin_recommend_width")
            row.prop(props, "pin_recommend_falloff")
            recommend.operator("cloth_distance.recommend_pin_area", icon='VIEWZOOM')
            recommend.label(text=f"候选顶点：{props.pin_recommend_count}")
            _draw_report(recommend, props.pin_recommend_report)
            recommend.prop(props, "pin_group_edit_name", text="写入固定组")
            confirm = recommend.row()
            confirm.operator("cloth_distance.confirm_pin_recommendation", icon='CHECKMARK')
            recommend.label(text="按世界 Z 高度推算；横躺模型请先调整朝向", icon='INFO')

        create = layout.box()
        create.label(text="固定顶点组工具")
        create.prop(props, "pin_group_edit_name")
        create.prop(props, "pin_assign_weight")
        row = create.row(align=True)
        row.operator("cloth_distance.create_pin_group", text="创建并绑定")
        if _professional_ui(context):
            row.operator("cloth_distance.rename_pin_group", text="重命名当前组")
        row = create.row(align=True)
        row.operator("cloth_distance.assign_pin_vertices", text="添加/更新所选")
        row.operator("cloth_distance.remove_pin_vertices", text="移除所选")
        if _professional_ui(context):
            create.prop(props, "pin_smooth_iterations")
            create.operator("cloth_distance.smooth_pin_weights")
        if context.mode != 'EDIT_MESH':
            create.label(text="添加、移除和平滑需进入编辑模式", icon='INFO')

        layout.separator()
        layout.label(text="权重检查与预览")
        if _professional_ui(context):
            layout.prop(props, "weight_jump_threshold")
        row = layout.row(align=True)
        row.operator("cloth_distance.check_weights", icon='CHECKMARK')
        row.operator("cloth_distance.visualize_pin_weights", text="显示固定权重")

        summary = layout.box()
        group_name = props.pin_group_name if props.pin_group_name else "未设置"
        summary.label(text=f"当前固定组：{group_name}")
        summary.label(text=f"有权重顶点：{props.pin_weighted_count}  |  完全固定：{props.pin_full_count}")
        summary.label(text=f"严重 {props.weight_errors}  |  警告 {props.weight_warnings}")

        report = layout.box()
        report.label(text="检查结果与对应处理方法", icon='INFO')
        _draw_report(report, props.weight_report, props.show_passed_checks)
        legend = layout.row()
        legend.label(text="预览：蓝=自由  →  红=完全固定", icon='INFO')
        if CDA_OT_clear_color_preview.poll(context):
            layout.operator("cloth_distance.clear_color_preview", icon='TRASH')


class CDA_PT_garment_relation(Panel):
    bl_label = "08  衣层关系与下摆处理（进阶）"
    bl_idname = "CDA_PT_garment_relation"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 10
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _professional_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        layout.operator("cloth_distance.show_garment_relation_steps", text="查看操作步骤", icon='QUESTION')
        select_box = layout.box()
        select_box.label(text="1. 指定两件衣服")
        select_box.prop(props, "garment_a")
        select_box.prop(props, "garment_b")
        select_box.operator("cloth_distance.capture_garments")
        select_box.prop(props, "garment_relation")

        analyze = layout.box()
        analyze.label(text="2. 分析与配置")
        analyze.operator("cloth_distance.analyze_garment_relation", icon='DRIVER_DISTANCE')
        analyze.prop(props, "garment_gap")
        analyze.prop(props, "garment_friction")
        inner, outer = _relation_objects(props)
        if inner and _find_collision(inner) and not inner.get(LAYER_AUTO_COLLISION_KEY):
            analyze.label(text="已有手动碰撞，沿用其厚度和摩擦", icon='INFO')
        else:
            analyze.label(text="逐层烘焙完成内层后才加碰撞", icon='INFO')
        analyze.operator("cloth_distance.apply_garment_relation", icon='MOD_PHYSICS')
        _draw_report(analyze, props.garment_relation_report, props.show_passed_checks)

        emergency = layout.box()
        emergency.alert = True
        emergency.label(text="3. 下摆碰撞排除（仅应急）", icon='ERROR')
        emergency.prop(props, "hem_exclusion_name")
        emergency.operator("cloth_distance.create_hem_exclusion")
        emergency.label(text="会排除与所有碰撞体的物体碰撞")
        emergency.label(text="请只选择被遮挡且允许穿透的区域")


class CDA_PT_fast_workflow(Panel):
    bl_label = "快速设置"
    bl_idname = "CDA_PT_fast_workflow"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 0
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _fast_ui(context)

    def draw(self, context):
        layout = self.layout
        props = context.scene.cloth_distance_advisor
        obj = context.active_object
        if obj is None or obj.type != 'MESH':
            layout.label(text="先选要模拟的衣服或网格", icon='INFO')
            return
        cloth, group = _active_pin_group(obj)
        locked = _cloth_locked(obj)
        layout.label(text=f"当前对象：{obj.name}", icon='MESH_DATA')
        if locked:
            cache = cloth.point_cache
            if cache.use_external or cache.is_baking:
                layout.label(text="外部缓存或烘焙中，暂不可修改", icon='LOCKED')
            else:
                layout.label(text=f"已烘焙 {cache.frame_start}–{cache.frame_end} 帧", icon='CHECKMARK')
                layout.label(text="修改设置前请先清除相关缓存", icon='INFO')
                if _layer_managed(obj):
                    layout.label(text=f"{_LAYER_GUIDE}清除分层烘焙", icon='INFO')
                else:
                    layout.operator("cloth_distance.clear_bake", icon='TRASH')
            return
        if cloth is None and (_find_collision(obj) or obj.get(LAYER_KEY) == 0):
            layout.label(text="这是碰撞体，烘焙请选回衣服", icon='INFO')
            if props.collision_environment == 'REQUIRED':
                layout.operator("cloth_distance.fast_character_collision", text="更新所选碰撞体", icon='MOD_PHYSICS')
            layout.label(text="如果它是衣服，请先在物理属性移除误加的碰撞", icon='INFO')
            return
        elif cloth and props.motion_mode == 'PINNED':
            layout.label(text=f"固定组：{group.name}" if group else "按 Tab 进入编辑模式，选择固定点",
                         icon='GROUP_VERTEX' if group else 'INFO')
        if _layer_managed(obj):
            layout.label(text=f"分层衣服，{_LAYER_GUIDE}逐层烘焙", icon='INFO')
        _draw_simulation_setup(layout, context, compact=True)
        _draw_scale_adaptation(layout, context, compact=True)

        preset = layout.box()
        preset_fields = {
            'WEARABLE': ("wearable_preset", "服装预设"),
            'FREE_OBJECT': ("free_object_preset", "自由物体预设"),
            'HAIR_RIBBON': ("hair_ribbon_preset", "毛发/飘带预设"),
            'NATURAL_SHEET': ("natural_sheet_preset", "自然薄片预设"),
        }
        preset_field, preset_label = preset_fields[props.simulation_purpose]
        preset.prop(props, preset_field, text=preset_label)
        if props.cloth_preset == 'USER':
            preset.prop(props, "user_preset_selected", text="我的预设")
        preset.operator("cloth_distance.view_cloth_preset", text="查看所选预设参数", icon='INFO')

        layout.operator("cloth_distance.merge_by_distance", text="1  清理重合点（按需）", icon='AUTOMERGE_ON')
        layout.operator("cloth_distance.analyze_and_apply", text="2  添加 / 更新布料预设", icon='MOD_CLOTH')

        step = 3
        if props.motion_mode == 'PINNED':
            pin = layout.row()
            pin.enabled = context.mode == 'EDIT_MESH'
            pin.operator("cloth_distance.fast_bind_pin_group", text=f"{step}  绑定所选固定顶点", icon='GROUP_VERTEX')
            step += 1
            disclosure = layout.row()
            disclosure.prop(
                props, "fast_show_pin_name", text="固定组名称（可选）", emboss=False,
                icon='DISCLOSURE_TRI_DOWN' if props.fast_show_pin_name else 'DISCLOSURE_TRI_RIGHT')
            if props.fast_show_pin_name:
                layout.prop(props, "fast_pin_group_name", text="名称")
                layout.label(text="留空：沿用现有固定组；没有时使用 CA_Pin", icon='INFO')
        else:
            layout.label(text="应用预设后解除固定组绑定" if group else "完全自由，无需固定", icon='INFO')

        if props.collision_environment == 'REQUIRED':
            layout.label(text="先选碰撞体，设置后选回衣服", icon='INFO')
            collision_text = ("设置角色碰撞"
                              if props.simulation_purpose in {'WEARABLE', 'HAIR_RIBBON'}
                                else "设置静态碰撞")
            collision_row = layout.row(align=True)
            target = collision_row.row(align=True)
            target.enabled = cloth is None
            target.operator("cloth_distance.fast_character_collision", text=f"{step}  {collision_text}", icon='MOD_PHYSICS')
            collision_row.operator("cloth_distance.remove_selected_cloth_collision", text="移除碰撞", icon='X')
            step += 1
        else:
            layout.label(text="无碰撞体：已跳过碰撞体设置", icon='CHECKMARK')
        wind = layout.row(align=True)
        wind.enabled = cloth is not None
        wind.operator("cloth_distance.add_test_wind", text=f"{step}  测试风（可选）", icon='FORCE_WIND')
        wind.operator("cloth_distance.remove_test_wind", text="删除风", icon='X')
        if cloth:
            layout.label(text="测试风也会影响其他受风对象", icon='INFO')
        step += 1

        row = layout.row(align=True)
        row.prop(props, "test_frame_start")
        row.prop(props, "test_frame_end")

        cloth = _find_cloth(obj) if obj and obj.type == 'MESH' else None
        if cloth is None:
            layout.label(text="烘焙前请选择带 Cloth 的布料对象", icon='INFO')
        bake = layout.row(align=True)
        bake.enabled = cloth is not None and context.mode == 'OBJECT' and not _layer_managed(obj)
        bake.operator("cloth_distance.bake", text=f"{step}  直接烘焙", icon='REC')
        bake.operator("cloth_distance.clear_bake", text="清除烘焙", icon='TRASH')


class _CDA_SimplePanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        props = getattr(context.scene, "cloth_distance_advisor", None)
        return props is not None and props.ui_mode == 'SIMPLE'


class CDA_PT_quick_start_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_quick_start_simple"
    bl_label = "快捷入口（可随时使用）"
    bl_order = 0

    def draw(self, context):
        CDA_PT_quick_start.draw(self, context)


class CDA_PT_scale_adaptation_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_scale_adaptation_simple"
    bl_label = "模型尺寸适配（首次或缩放后）"
    bl_order = 2

    def draw(self, context):
        _draw_scale_adaptation(self.layout, context)


class CDA_PT_simulation_setup_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_simulation_setup_simple"
    bl_label = "模拟用途与环境"
    bl_order = 1

    def draw(self, context):
        _draw_simulation_setup(self.layout, context)


class CDA_PT_cleanup_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_cleanup_simple"
    bl_label = "01  网格清理"
    bl_order = 3

    def draw(self, context):
        CDA_PT_cleanup.draw(self, context)


class CDA_PT_analysis_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_analysis_simple"
    bl_label = "02  网格分析与距离推荐"
    bl_order = 4

    def draw(self, context):
        CDA_PT_analysis.draw(self, context)


class CDA_PT_weights_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_weights_simple"
    bl_label = "03  固定权重与检查"
    bl_order = 5

    def draw(self, context):
        CDA_PT_weights.draw(self, context)


class CDA_PT_colliders_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_colliders_simple"
    bl_label = "04  碰撞体助手"
    bl_order = 6
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        CDA_PT_colliders.draw(self, context)


class CDA_PT_test_wind_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_test_wind_simple"
    bl_label = "05  静态风力测试（可选）"
    bl_order = 7

    def draw(self, context):
        CDA_PT_test_wind.draw(self, context)


class CDA_PT_health_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_health_simple"
    bl_label = "06  布料模拟体检"
    bl_order = 8

    def draw(self, context):
        CDA_PT_health.draw(self, context)


class CDA_PT_cache_simple(_CDA_SimplePanel, Panel):
    bl_idname = "CDA_PT_cache_simple"
    bl_label = "07  测试范围与烘焙"
    bl_order = 9

    def draw(self, context):
        CDA_PT_cache.draw(self, context)


class CDA_PT_footer(Panel):
    bl_label = ""
    bl_idname = "CDA_PT_footer"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "布料"
    bl_parent_id = "CDA_PT_panel"
    bl_order = 99
    bl_options = {'HIDE_HEADER'}

    def draw(self, context):
        row = self.layout.row()
        row.label(text="© 2026 huatiti（Cloth Assistant v3.6.0）")


classes = (
    CDA_Properties,
    CDA_OT_analyze,
    CDA_OT_calibrate_scale,
    CDA_OT_redetect_scale,
    CDA_OT_set_scale_one,
    CDA_OT_apply,
    CDA_OT_apply_quality_settings,
    CDA_OT_apply_cloth_preset,
    CDA_OT_view_cloth_preset,
    CDA_OT_read_cloth_preset,
    CDA_OT_save_user_preset,
    CDA_OT_delete_user_preset,
    CDA_OT_merge_by_distance,
    CDA_OT_check_potential_seams,
    CDA_OT_show_seam_candidates,
    CDA_OT_merge_seam_candidates,
    CDA_OT_analyze_and_apply,
    CDA_OT_full_check,
    CDA_OT_health_check,
    CDA_OT_create_pin_group,
    CDA_OT_fast_bind_pin_group,
    CDA_OT_rename_pin_group,
    CDA_OT_assign_pin_vertices,
    CDA_OT_remove_pin_vertices,
    CDA_OT_smooth_pin_weights,
    CDA_OT_recommend_pin_area,
    CDA_OT_confirm_pin_recommendation,
    CDA_OT_check_weights,
    CDA_OT_visualize_pin_weights,
    CDA_OT_visualize_density,
    CDA_OT_clear_color_preview,
    CDA_OT_scan_decorations,
    CDA_OT_separate_decoration_candidates,
    CDA_OT_separate_selected_decoration,
    CDA_OT_bind_decoration_surface,
    CDA_OT_add_test_wind,
    CDA_OT_remove_test_wind,
    CDA_OT_set_test_range,
    CDA_OT_bake,
    CDA_OT_clear_bake,
    CDA_OT_analyze_colliders,
    CDA_OT_apply_colliders,
    CDA_OT_fast_character_collision,
    CDA_OT_remove_selected_cloth_collision,
    CDA_OT_create_collision_proxy,
    CDA_OT_delete_collision_proxy,
    CDA_OT_show_garment_relation_steps,
    CDA_OT_show_multilayer_steps,
    CDA_OT_capture_garments,
    CDA_OT_analyze_garment_relation,
    CDA_OT_apply_garment_relation,
    CDA_OT_create_hem_exclusion,
    CDA_OT_assign_layer,
    CDA_OT_remove_layer,
    CDA_OT_check_layers,
    CDA_OT_bake_layers,
    CDA_OT_clear_layer_bakes,
    CDA_OT_diagnose_symptom,
    CDA_OT_apply_diagnose_fix,
    CDA_OT_detect_penetration,
    CDA_OT_jump_penetration_frame,
    CDA_OT_show_penetration_solutions,
    CDA_OT_create_penetration_group,
    CDA_OT_mmd_enable_physics,
    CDA_OT_mmd_apply_world_settings,
    CDA_OT_mmd_clear_world_bake,
    CDA_OT_mmd_bake_world,
    CDA_OT_mmd_bake_selected_bones,
    CDA_OT_mmd_check_selected_bake,
    CDA_OT_mmd_disable_physics,
    CDA_PT_panel,
    CDA_PT_detection_mode,
    CDA_PT_fast_workflow,
    CDA_PT_simulation_setup,
    CDA_PT_scale_adaptation,
    CDA_PT_analysis,
    CDA_PT_health,
    CDA_PT_weights,
    CDA_PT_density,
    CDA_PT_cleanup,
    CDA_PT_decorations,
    CDA_PT_colliders,
    CDA_PT_test_wind,
    CDA_PT_garment_relation,
    CDA_PT_multilayer,
    CDA_PT_cache,
    CDA_PT_mmd_selected_bake,
    CDA_PT_simulation_setup_simple,
    CDA_PT_scale_adaptation_simple,
    CDA_PT_cleanup_simple,
    CDA_PT_analysis_simple,
    CDA_PT_weights_simple,
    CDA_PT_colliders_simple,
    CDA_PT_test_wind_simple,
    CDA_PT_health_simple,
    CDA_PT_cache_simple,
    CDA_PT_footer,
)


def register():
    if hasattr(bpy.types.Scene, "cloth_distance_advisor"):
        raise RuntimeError("布料助手已启用。请先禁用另一版本并重启 Blender，再启用当前版本。")
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.cloth_distance_advisor = PointerProperty(type=CDA_Properties)


def unregister():
    del bpy.types.Scene.cloth_distance_advisor
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()

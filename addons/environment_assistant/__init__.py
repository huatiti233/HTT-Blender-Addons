bl_info = {
    "name": "环境助手 (Environment Assistant)",
    "author": "huatiti",
    "version": (1, 3, 0),
    "blender": (4, 2, 0),
    "location": "3D视图 > 侧栏 > 环境助手",
    "description": "实时管理写实人物灯光预设、HDR天空球和环境微调",
    "category": "Lighting",
}

import os
import bpy
from math import cos, radians, sin
from mathutils import Vector
from bpy.props import EnumProperty, FloatProperty, PointerProperty, StringProperty

VERSION = "1.3.0"

OWNER_KEY = "htt_environment_assistant_owner"
OWNER_VALUE = "environment_assistant"
ROLE_KEY = "htt_environment_assistant_role"
RIG_COLLECTION = "HTT_环境助手灯光"
WORLD_PREFIX = "EA World - "
HDRI_RESOURCE_DIR = os.path.join(os.path.dirname(__file__), "resources", "hdri")
REF_LIGHT_DISTANCE = 3.2
SPOT_ENERGY_GAIN = 3.6
_WORLD_UPDATE_GUARD = False
_LIGHT_UPDATE_GUARD = False


def eevee_engine():
    return 'BLENDER_EEVEE' if bpy.app.version >= (5, 0, 0) else 'BLENDER_EEVEE_NEXT'


def physical_sky_type():
    return 'MULTIPLE_SCATTERING' if bpy.app.version >= (5, 0, 0) else 'NISHITA'


def sky_version_gain():
    # Blender 5.x Multiple Scattering 天空亮度高于 4.x Nishita，做版本亮度归一。
    return 0.58 if bpy.app.version >= (5, 0, 0) else 1.0


def ensure_world_nodes(world):
    if bpy.app.version < (5, 0, 0):
        world.use_nodes = True


def _style(
    label, description, layout, world, world_strength,
    key_color, key_power, rim_a, rim_b, rim_power,
    fill_color, fill_power, exposure,
    rim_a_ratio=1.0, rim_b_ratio=0.45,
):
    return {
        "label": label,
        "description": description,
        "layout": layout,
        "world": world,
        "world_strength": world_strength,
        "key_color": key_color,
        "key_power": key_power,
        "rim_a": rim_a,
        "rim_b": rim_b,
        "rim_power": rim_power,
        "rim_a_ratio": rim_a_ratio,
        "rim_b_ratio": rim_b_ratio,
        "fill_color": fill_color,
        "fill_power": fill_power,
        "exposure": exposure,
    }


# 全部 30 套预设基于 EEVEE + AgX (中高/高对比) 写实人像物理照度标定：
# 面板功率代表等效 3.2m 处的参考瓦数，实际布灯按真实距离平方反比自动换算，
# 切换头像/半身/全身或不同身高模型时照度保持恒定，杜绝过曝与补光反超主光。
STYLES = {
    # ---- 人像棚拍 (PORTRAIT) ----
    "FIGURE_SOFTBOX": _style(
        "手办柔光棚", "大面积八角柔光塑造通透肤质与漆面高光，3.5:1克制补光保真色彩",
        "SOFTBOX", (0.022, 0.024, 0.029, 1.0), 0.06,
        (1.00, 0.96, 0.91), 128.0, (1.00, 0.92, 0.82), (0.76, 0.88, 1.00), 78.0,
        (0.84, 0.90, 1.00), 36.0, 0.00, rim_a_ratio=1.0, rim_b_ratio=0.42,
    ),
    "CLASSIC_THREE_POINT": _style(
        "经典三点布光", "45度标准立体主光、干净冷灰补光与斜对角发丝轮廓光",
        "CLASSIC", (0.015, 0.016, 0.020, 1.0), 0.05,
        (1.00, 0.93, 0.85), 130.0, (1.00, 0.84, 0.68), (0.72, 0.85, 1.00), 82.0,
        (0.74, 0.84, 1.00), 30.0, 0.00, rim_a_ratio=1.0, rim_b_ratio=0.35,
    ),
    "BUTTERFLY_BEAUTY": _style(
        "蝴蝶美妆光", "正面高位柔光碟配低位反光板与高位发丝光，脸部清透无底光感",
        "BEAUTY", (0.024, 0.022, 0.022, 1.0), 0.06,
        (1.00, 0.96, 0.93), 124.0, (1.00, 0.97, 0.94), (0.85, 0.91, 1.00), 66.0,
        (1.00, 0.94, 0.90), 40.0, 0.00, rim_a_ratio=1.0, rim_b_ratio=0.22,
    ),
    "REMBRANDT_PORTRAIT": _style(
        "伦勃朗人像", "高位侧前格栅柔光与7:1深沉冷影，突出立体三角光与油画质感",
        "REMBRANDT", (0.010, 0.009, 0.011, 1.0), 0.035,
        (1.00, 0.84, 0.66), 126.0, (1.00, 0.72, 0.45), (0.58, 0.72, 0.95), 75.0,
        (0.62, 0.74, 0.96), 18.0, -0.08, rim_a_ratio=1.0, rim_b_ratio=0.18,
    ),
    "SPLIT_DRAMA": _style(
        "侧分戏剧光", "侧面收束硬朗柔光配极克制回光，呈现雕塑级明暗分割",
        "SPLIT", (0.005, 0.005, 0.008, 1.0), 0.02,
        (1.00, 0.82, 0.64), 135.0, (0.68, 0.82, 1.00), (1.00, 0.62, 0.34), 95.0,
        (0.52, 0.66, 0.92), 10.0, -0.16, rim_a_ratio=1.0, rim_b_ratio=0.20,
    ),
    "PRODUCT_RIM": _style(
        "商品双轮廓", "双侧瘦长条形柔光箱拉出修长高光带，突出皮肤、皮革与金属质感",
        "PRODUCT", (0.009, 0.011, 0.015, 1.0), 0.03,
        (0.94, 0.97, 1.00), 108.0, (1.00, 0.84, 0.68), (0.66, 0.86, 1.00), 138.0,
        (0.78, 0.84, 0.96), 24.0, -0.04, rim_a_ratio=1.0, rim_b_ratio=0.95,
    ),
    "SOFT_PORTRAIT": _style(
        "柔雾人像", "低对比温润柔光与呼吸感阴影，适合浅色服饰与文艺肖像",
        "SOFTBOX", (0.025, 0.021, 0.020, 1.0), 0.065,
        (1.00, 0.92, 0.85), 118.0, (1.00, 0.86, 0.74), (0.78, 0.86, 1.00), 56.0,
        (0.94, 0.86, 0.88), 44.0, 0.04, rim_a_ratio=1.0, rim_b_ratio=0.35,
    ),

    # ---- 氛围风格 (MOOD) ----
    "CRIMSON_STUDIO": _style(
        "绯红摄影棚", "干净暖白面光保真肤色，绯红与玫红条形轮廓配暗酒红棚景",
        "REMBRANDT", (0.12, 0.006, 0.012, 1.0), 0.045,
        (1.00, 0.92, 0.86), 122.0, (1.00, 0.16, 0.14), (1.00, 0.22, 0.42), 118.0,
        (0.86, 0.56, 0.58), 22.0, -0.10, rim_a_ratio=1.0, rim_b_ratio=0.65,
    ),
    "DARK_NEON": _style(
        "暗夜霓虹", "清透克制面光保住写实五官，高反差洋红与赛博青长条霓虹勾边",
        "PRODUCT", (0.004, 0.003, 0.010, 1.0), 0.025,
        (0.96, 0.88, 0.95), 96.0, (1.00, 0.14, 0.52), (0.12, 0.82, 1.00), 158.0,
        (0.52, 0.46, 0.88), 18.0, -0.12, rim_a_ratio=1.0, rim_b_ratio=1.0,
    ),
    "BRIGHT_STAGE": _style(
        "柔亮舞台", "明快暖白主光配香槟金与天青舞台轮廓，亮而不飘",
        "SOFTBOX", (0.012, 0.010, 0.020, 1.0), 0.04,
        (1.00, 0.94, 0.89), 132.0, (1.00, 0.72, 0.48), (0.38, 0.76, 1.00), 105.0,
        (0.78, 0.76, 1.00), 36.0, 0.04, rim_a_ratio=0.95, rim_b_ratio=1.0,
    ),
    "MOON_BLUE": _style(
        "冷月银蓝", "清冷银白月光主照不发灰发紫，冰青轮廓与静谧深蓝暗部",
        "REMBRANDT", (0.004, 0.008, 0.020, 1.0), 0.03,
        (0.78, 0.88, 1.00), 112.0, (0.54, 0.86, 1.00), (0.64, 0.56, 1.00), 115.0,
        (0.48, 0.58, 0.86), 22.0, -0.14, rim_a_ratio=1.0, rim_b_ratio=0.45,
    ),
    "SUNSET_GOLD": _style(
        "暮色鎏金", "真实黄金时刻大逆光勾勒发丝，柔和暖阳前补面与暮色暗部",
        "BACKLIT", (0.018, 0.008, 0.005, 1.0), 0.035,
        (1.00, 0.86, 0.72), 92.0, (1.00, 0.54, 0.20), (0.52, 0.68, 1.00), 165.0,
        (0.76, 0.52, 0.58), 22.0, -0.06, rim_a_ratio=1.0, rim_b_ratio=0.38,
    ),
    "CANDY_STAGE": _style(
        "糖果舞台", "奶油微粉面光配桃粉与薄荷青长条双轮廓，杂志棚拍质感",
        "PRODUCT", (0.012, 0.005, 0.020, 1.0), 0.038,
        (1.00, 0.88, 0.92), 120.0, (1.00, 0.36, 0.68), (0.26, 0.92, 1.00), 122.0,
        (0.78, 0.72, 1.00), 36.0, 0.04, rim_a_ratio=1.0, rim_b_ratio=0.95,
    ),
    "TOP_STAGE_SPOT": _style(
        "顶部舞台聚光", "黑暗剧场前高位柔边聚光下打，兼顾立体眼神光与冷暖氛围边",
        "TOP_SPOT", (0.0012, 0.0012, 0.0024, 1.0), 0.01,
        (1.00, 0.92, 0.80), 132.0, (0.38, 0.64, 1.00), (0.78, 0.42, 0.95), 72.0,
        (0.58, 0.70, 0.95), 22.0, -0.18, rim_a_ratio=0.85, rim_b_ratio=0.75,
    ),
    "CROSS_STAGE_SPOT": _style(
        "双侧交汇聚光", "暗舞台左右琥珀与冰蓝双束聚光斜前交汇，冷暖夹光不脏脸",
        "CROSS_SPOT", (0.001, 0.001, 0.002, 1.0), 0.008,
        (1.00, 0.62, 0.36), 115.0, (0.62, 0.46, 0.92), (0.32, 0.68, 0.98), 42.0,
        (0.36, 0.74, 1.00), 105.0, -0.20, rim_a_ratio=0.70, rim_b_ratio=0.70,
    ),

    # ---- 动漫人物 / 高调清透 (ANIME) ----
    "ANIME_CLEAR": _style(
        "日系通透", "清澈自然天光配浅蓝透明阴影，皮肤清亮透气不发白",
        "SOFTBOX", (0.028, 0.034, 0.044, 1.0), 0.075,
        (1.00, 0.97, 0.93), 138.0, (1.00, 0.95, 0.86), (0.70, 0.88, 1.00), 76.0,
        (0.78, 0.90, 1.00), 46.0, 0.06, rim_a_ratio=1.0, rim_b_ratio=0.45,
    ),
    "ANIME_CREAM": _style(
        "奶油柔光", "奶杏暖白高位美妆光与温柔蜜桃反光板，润泽细腻",
        "BEAUTY", (0.032, 0.026, 0.022, 1.0), 0.07,
        (1.00, 0.93, 0.84), 134.0, (1.00, 0.88, 0.74), (0.84, 0.89, 1.00), 66.0,
        (1.00, 0.89, 0.82), 48.0, 0.08, rim_a_ratio=1.0, rim_b_ratio=0.25,
    ),
    "ANIME_PORCELAIN": _style(
        "清透白瓷", "冷白清透棚拍光与淡冰蓝柔补，凸显白皙皮肤与精致发丝",
        "BEAUTY", (0.024, 0.028, 0.038, 1.0), 0.07,
        (0.91, 0.96, 1.00), 132.0, (0.84, 0.93, 1.00), (0.86, 0.78, 1.00), 78.0,
        (0.80, 0.88, 1.00), 44.0, 0.05, rim_a_ratio=1.0, rim_b_ratio=0.40,
    ),
    "ANIME_DREAM": _style(
        "梦幻粉蓝", "柔粉白洁净面光配樱粉与晴空青双长条光，轻盈梦幻",
        "PRODUCT", (0.020, 0.018, 0.034, 1.0), 0.055,
        (1.00, 0.90, 0.95), 116.0, (1.00, 0.48, 0.78), (0.40, 0.82, 1.00), 112.0,
        (0.76, 0.84, 1.00), 36.0, 0.04, rim_a_ratio=1.0, rim_b_ratio=0.95,
    ),

    # ---- 电影氛围 (CINEMA) ----
    "CINEMA_WINDOW": _style(
        "窗边晨光", "真实落地窗单向晨曦侧光配室内冷天光暗部，极具胶片质感",
        "REMBRANDT", (0.016, 0.018, 0.024, 1.0), 0.045,
        (1.00, 0.87, 0.70), 132.0, (1.00, 0.82, 0.58), (0.66, 0.80, 1.00), 52.0,
        (0.66, 0.80, 1.00), 24.0, -0.04, rim_a_ratio=1.0, rim_b_ratio=0.15,
    ),
    "CINEMA_SUNSET": _style(
        "黄昏逆光", "强力暖橘落日逆光勾勒发丝轮廓，温柔余晖面光保持面部层次",
        "BACKLIT", (0.020, 0.010, 0.008, 1.0), 0.04,
        (1.00, 0.84, 0.68), 88.0, (1.00, 0.52, 0.18), (1.00, 0.66, 0.34), 175.0,
        (0.74, 0.54, 0.52), 22.0, -0.06, rim_a_ratio=1.0, rim_b_ratio=0.45,
    ),
    "CINEMA_LONE": _style(
        "深夜孤灯", "孤寂暖钨丝侧灯与深邃暗部，反侧微弱月蓝轻勾边缘",
        "SPLIT", (0.004, 0.005, 0.010, 1.0), 0.018,
        (1.00, 0.74, 0.46), 104.0, (1.00, 0.62, 0.32), (0.48, 0.68, 0.96), 46.0,
        (0.42, 0.56, 0.82), 10.0, -0.26, rim_a_ratio=0.30, rim_b_ratio=1.0,
    ),
    "CINEMA_DUAL": _style(
        "冷暖对峙", "院线青橙电影美学，琥珀暖侧主光与青蓝暗部及锐利冷暖边",
        "SPLIT", (0.005, 0.008, 0.014, 1.0), 0.022,
        (1.00, 0.76, 0.54), 118.0, (1.00, 0.42, 0.16), (0.18, 0.74, 1.00), 125.0,
        (0.44, 0.72, 0.94), 18.0, -0.15, rim_a_ratio=0.75, rim_b_ratio=1.0,
    ),

    # ---- 舞台演出 (STAGE) ----
    "STAGE_IDOL": _style(
        "偶像舞台", "清亮聚光感舞台面光配玫粉与宝蓝双长条轮廓，闪耀不爆白",
        "CLASSIC", (0.014, 0.010, 0.024, 1.0), 0.04,
        (1.00, 0.94, 0.90), 136.0, (1.00, 0.32, 0.58), (0.30, 0.66, 1.00), 125.0,
        (0.80, 0.78, 1.00), 38.0, 0.04, rim_a_ratio=1.0, rim_b_ratio=1.0,
    ),
    "STAGE_VIOLET": _style(
        "紫电霓虹", "淡紫银白与魅蓝双侧舞台聚光交汇，电紫与青色长条轮廓提边",
        "CROSS_SPOT", (0.006, 0.004, 0.018, 1.0), 0.022,
        (0.86, 0.78, 1.00), 112.0, (0.76, 0.24, 1.00), (0.16, 0.84, 1.00), 120.0,
        (0.44, 0.78, 1.00), 78.0, -0.15, rim_a_ratio=1.0, rim_b_ratio=0.95,
    ),
    "STAGE_GOLD": _style(
        "黑金舞台", "奢华香槟金顶部聚光与双流金长条轮廓，深沉黑金大片感",
        "TOP_SPOT", (0.004, 0.003, 0.002, 1.0), 0.012,
        (1.00, 0.86, 0.62), 124.0, (1.00, 0.68, 0.26), (1.00, 0.82, 0.46), 128.0,
        (0.72, 0.58, 0.40), 22.0, -0.18, rim_a_ratio=1.0, rim_b_ratio=0.85,
    ),
    "STAGE_RED_BLUE": _style(
        "红蓝交锋", "绯暖与深海蓝双束舞台聚光对撞，搭配烈红与电蓝利落边缘光",
        "CROSS_SPOT", (0.004, 0.003, 0.010, 1.0), 0.015,
        (1.00, 0.56, 0.48), 112.0, (1.00, 0.16, 0.16), (0.14, 0.54, 1.00), 132.0,
        (0.30, 0.64, 1.00), 96.0, -0.18, rim_a_ratio=1.0, rim_b_ratio=1.0,
    ),

    # ---- 特殊氛围 (FANTASY) ----
    "FANTASY_HOLY": _style(
        "圣洁降临", "圣洁暖白高位光柱配璀璨金白发丝光晕与清蓝天光辅边",
        "TOP_SPOT", (0.018, 0.016, 0.014, 1.0), 0.04,
        (1.00, 0.94, 0.80), 142.0, (1.00, 0.88, 0.64), (0.78, 0.88, 1.00), 128.0,
        (0.96, 0.92, 0.84), 30.0, 0.04, rim_a_ratio=1.0, rim_b_ratio=0.75,
    ),
    "FANTASY_DARK": _style(
        "暗黑压迫", "低沉冷暗侧光与12:1深邃暗影，猩红与幽蓝刀锋轮廓勾边",
        "SPLIT", (0.003, 0.002, 0.005, 1.0), 0.01,
        (0.84, 0.72, 0.78), 76.0, (0.96, 0.16, 0.22), (0.26, 0.44, 0.92), 138.0,
        (0.38, 0.34, 0.48), 6.0, -0.35, rim_a_ratio=1.0, rim_b_ratio=0.80,
    ),
    "FANTASY_SILHOUETTE": _style(
        "纯黑剪影", "极弱暗面保留微弱形态，强力冰蓝与幽紫双逆光勾勒剪影",
        "BACKLIT", (0.001, 0.001, 0.003, 1.0), 0.005,
        (0.58, 0.68, 0.88), 10.0, (0.48, 0.78, 1.00), (0.72, 0.46, 1.00), 220.0,
        (0.30, 0.36, 0.50), 0.0, -0.45, rim_a_ratio=1.0, rim_b_ratio=0.92,
    ),
}

_PRESET_CATEGORY_LABELS = {
    'PORTRAIT': '人像棚拍',
    'MOOD': '氛围风格',
    'ANIME': '动漫人物',
    'CINEMA': '电影氛围',
    'STAGE': '舞台演出',
    'FANTASY': '特殊氛围',
}

PRESET_CATEGORY = {}
for _key in STYLES:
    if _key in {
        'FIGURE_SOFTBOX', 'CLASSIC_THREE_POINT', 'BUTTERFLY_BEAUTY',
        'REMBRANDT_PORTRAIT', 'SPLIT_DRAMA', 'PRODUCT_RIM', 'SOFT_PORTRAIT',
    }:
        PRESET_CATEGORY[_key] = 'PORTRAIT'
    elif _key.split('_', 1)[0] in {'ANIME', 'CINEMA', 'STAGE', 'FANTASY'}:
        PRESET_CATEGORY[_key] = _key.split('_', 1)[0]
    else:
        PRESET_CATEGORY[_key] = 'MOOD'

STYLE_CATEGORY_ITEMS = tuple((key, label, label) for key, label in _PRESET_CATEGORY_LABELS.items())
_STYLE_ITEM_CACHE = {}


def style_items_for_category(self, _context):
    category = getattr(self, 'style_category', 'PORTRAIT')
    if category not in _STYLE_ITEM_CACHE:
        _STYLE_ITEM_CACHE[category] = tuple(
            (key, value['label'], value['description'])
            for key, value in STYLES.items()
            if PRESET_CATEGORY.get(key) == category
        )
    return _STYLE_ITEM_CACHE[category]


def _lamp(pos, shape='DISK', size=(2.0, 2.0), spread=110.0, aim_z=0.0):
    return {'pos': pos, 'shape': shape, 'size': size, 'spread': spread, 'aim_z': aim_z}


# 专业摄影棚布光几何：坐标 (前后, 左右, 高度) 相对人物视觉焦点与 scale 比例；
# 支持八角柔光箱 (DISK)、条形柔光箱 (RECTANGLE) 与蜂巢格栅扩散角 (spread)。
LIGHTING_LAYOUTS = {
    'SOFTBOX': {
        'KEY':      _lamp((3.10, -1.95, 1.55), 'DISK',      (2.20, 2.20), 115.0,  0.04),
        'FILL':     _lamp((2.35,  2.45, 0.35), 'RECTANGLE', (2.30, 2.70), 135.0, -0.04),
        'RIM_WARM': _lamp((-1.85, 2.35, 1.45), 'RECTANGLE', (0.65, 2.40),  80.0,  0.10),
        'RIM_COOL': _lamp((-1.95, -2.45, 1.25), 'RECTANGLE', (0.85, 2.20), 95.0,  0.06),
    },
    'CLASSIC': {
        'KEY':      _lamp((2.75, -2.45, 1.85), 'DISK',      (1.85, 1.85), 100.0,  0.04),
        'FILL':     _lamp((2.20,  2.55, 0.45), 'RECTANGLE', (2.20, 2.50), 130.0, -0.04),
        'RIM_WARM': _lamp((-2.10, 2.15, 1.75), 'RECTANGLE', (0.60, 2.20),  75.0,  0.14),
        'RIM_COOL': _lamp((-1.80, -2.55, 1.20), 'RECTANGLE', (0.80, 2.00), 90.0,  0.06),
    },
    'BEAUTY': {
        'KEY':      _lamp((3.15,  0.00, 2.25), 'DISK',      (2.10, 2.10), 110.0,  0.05),
        'FILL':     _lamp((2.60,  0.00, -1.05), 'RECTANGLE', (2.40, 1.05), 125.0, -0.06),
        'RIM_WARM': _lamp((-1.65, 0.35, 2.65), 'RECTANGLE', (1.65, 0.55),  85.0,  0.22),
        'RIM_COOL': _lamp((-1.95, -2.25, 1.25), 'RECTANGLE', (0.75, 2.00), 95.0,  0.08),
    },
    'REMBRANDT': {
        'KEY':      _lamp((2.35, -2.85, 2.05), 'RECTANGLE', (1.45, 2.05),  76.0,  0.05),
        'FILL':     _lamp((2.15,  2.85, 0.55), 'RECTANGLE', (2.40, 2.40), 135.0,  0.00),
        'RIM_WARM': _lamp((-2.25, 2.05, 1.65), 'RECTANGLE', (0.52, 2.25),  68.0,  0.12),
        'RIM_COOL': _lamp((-1.85, -2.65, 1.15), 'RECTANGLE', (0.75, 1.90), 85.0,  0.05),
    },
    'SPLIT': {
        'KEY':      _lamp((0.65, -3.45, 1.25), 'RECTANGLE', (1.05, 2.10),  64.0,  0.04),
        'FILL':     _lamp((1.85,  3.00, 0.35), 'RECTANGLE', (2.10, 2.10), 130.0,  0.00),
        'RIM_WARM': _lamp((-2.20, 2.25, 1.55), 'RECTANGLE', (0.48, 2.30),  65.0,  0.10),
        'RIM_COOL': _lamp((-2.00, -2.55, 1.35), 'RECTANGLE', (0.50, 2.20), 65.0,  0.08),
    },
    'PRODUCT': {
        'KEY':      _lamp((2.85, -1.85, 1.35), 'RECTANGLE', (1.80, 2.50), 105.0,  0.02),
        'FILL':     _lamp((2.55,  2.15, 0.45), 'RECTANGLE', (1.85, 2.35), 120.0, -0.02),
        'RIM_WARM': _lamp((-1.45, -2.95, 1.15), 'RECTANGLE', (0.55, 2.95), 70.0,  0.05),
        'RIM_COOL': _lamp((-1.45,  2.95, 1.15), 'RECTANGLE', (0.55, 2.95), 70.0,  0.05),
    },
    'BACKLIT': {
        'KEY':      _lamp((3.25, -1.45, 1.10), 'DISK',      (2.30, 2.30), 125.0,  0.02),
        'FILL':     _lamp((2.55,  2.35, 0.40), 'RECTANGLE', (2.40, 2.20), 140.0, -0.02),
        'RIM_WARM': _lamp((-2.40, -2.15, 1.85), 'DISK',     (1.15, 1.15),  75.0,  0.14),
        'RIM_COOL': _lamp((-2.15,  2.35, 1.45), 'RECTANGLE', (0.80, 2.30), 85.0,  0.10),
    },
    'TOP_SPOT': {
        'KEY':      _lamp((1.38,  0.00, 3.85), 'DISK',      (0.85, 0.85),  62.0,  0.04),
        'FILL':     _lamp((2.85,  0.00, -0.35), 'DISK',     (2.20, 2.20), 135.0, -0.04),
        'RIM_WARM': _lamp((-1.75, -2.45, 1.55), 'RECTANGLE', (0.55, 2.40), 72.0,  0.08),
        'RIM_COOL': _lamp((-1.75,  2.45, 1.55), 'RECTANGLE', (0.55, 2.40), 72.0,  0.08),
    },
    'CROSS_SPOT': {
        'KEY':      _lamp((1.15, -3.40, 1.85), 'DISK',      (0.65, 0.65),  55.0,  0.05),
        'FILL':     _lamp((1.15,  3.40, 1.85), 'DISK',      (0.65, 0.65),  55.0,  0.05),
        'RIM_WARM': _lamp((-2.15, -2.05, 1.55), 'RECTANGLE', (0.55, 2.20), 75.0,  0.08),
        'RIM_COOL': _lamp((-2.15,  2.05, 1.55), 'RECTANGLE', (0.55, 2.20), 75.0,  0.08),
    },
}

SPOT_LAYOUTS = {
    'TOP_SPOT': {'KEY': (0.64, 0.52)},
    'CROSS_SPOT': {'KEY': (0.54, 0.45), 'FILL': (0.54, 0.45)},
}

WORLD_PRESETS = {
    'CLEAR_NOON':    {'label': '晴空正午', 'kind': 'SKY',      'strength': 0.16, 'elevation': 0.82,  'rotation': 0.35, 'air': 1.0,  'dust': 0.7, 'ozone': 1.0},
    'SOFT_OVERCAST': {'label': '柔云阴天', 'kind': 'SKY',      'strength': 0.22, 'elevation': 1.18,  'rotation': 1.15, 'air': 1.35, 'dust': 2.8, 'ozone': 1.0},
    'GOLDEN_SUNSET': {'label': '金色黄昏', 'kind': 'SKY',      'strength': 0.20, 'elevation': 0.12,  'rotation': 4.85, 'air': 1.0,  'dust': 4.2, 'ozone': 0.85},
    'ROSE_DAWN':     {'label': '玫瑰黎明', 'kind': 'SKY',      'strength': 0.18, 'elevation': 0.08,  'rotation': 1.75, 'air': 1.15, 'dust': 3.3, 'ozone': 1.2},
    'BLUE_HOUR':     {'label': '蓝调时刻', 'kind': 'SKY',      'strength': 0.16, 'elevation': -0.035,'rotation': 5.35, 'air': 1.3,  'dust': 2.0, 'ozone': 1.45},
    'MOON_NIGHT':    {'label': '冷月夜',   'kind': 'GRADIENT', 'strength': 0.14, 'top': (0.005, 0.011, 0.048, 1.0), 'horizon': (0.065, 0.115, 0.24, 1.0), 'bottom': (0.002, 0.004, 0.010, 1.0)},
    'SOFTBOX_WHITE': {'label': '柔白棚拍', 'kind': 'GRADIENT', 'strength': 0.26, 'top': (0.16, 0.18, 0.22, 1.0),   'horizon': (0.52, 0.56, 0.62, 1.0),  'bottom': (0.045, 0.050, 0.062, 1.0)},
    'WARM_STUDIO':   {'label': '暖灰棚拍', 'kind': 'GRADIENT', 'strength': 0.24, 'top': (0.12, 0.085, 0.07, 1.0),  'horizon': (0.46, 0.31, 0.22, 1.0),  'bottom': (0.032, 0.022, 0.020, 1.0)},
    'NEON_NIGHT':    {'label': '霓虹夜景', 'kind': 'GRADIENT', 'strength': 0.20, 'top': (0.012, 0.003, 0.038, 1.0),'horizon': (0.02, 0.18, 0.30, 1.0),  'bottom': (0.09, 0.004, 0.048, 1.0)},
    'DEEP_SPACE':    {'label': '深空星点', 'kind': 'SPACE',    'strength': 0.18, 'top': (0.002, 0.003, 0.012, 1.0),'horizon': (0.020, 0.008, 0.048, 1.0),'bottom': (0.0005, 0.0008, 0.003, 1.0)},
}
WORLD_ITEMS = tuple((key, value['label'], '建立可继续编辑的程序化世界环境') for key, value in WORLD_PRESETS.items())

HDRI_PRESETS = {
    'STUDIO_SMALL_1K':      ('暗棚柔光 1K',     'studio_small_05_1k.hdr',                       0.38, '摄影棚顶灯与大型反光板'),
    'AUTUMN_FIELD_1K':      ('秋野暖阳 1K',     'autumn_field_puresky_1k.hdr',                  0.26, '暖色自然天空'),
    'CITRUS_ORCHARD_1K':    ('果园柔云 1K',     'citrus_orchard_puresky_1k.hdr',                0.30, '低反差柔云人像'),
    'CITRUS_ROAD_1K':       ('果园道路柔光 1K', 'citrus_orchard_road_puresky_1k.hdr',           0.28, '低角度暖阳与柔云'),
    'KLOOFENDAL_CLOUDY_1K': ('晴云蓝天 1K',     'kloofendal_48d_partly_cloudy_puresky_1k.hdr',  0.22, '蓝天积云与方向日光'),
    'QWANTANI_DUSK2_1K':    ('紫蓝黄昏 1K',     'qwantani_dusk_2_puresky_1k.hdr',               0.34, '冷蓝暮色与暖色天际线'),
    'QWANTANI_MOON_1K':     ('月夜天光 1K',     'qwantani_moon_noon_puresky_1k.hdr',            0.40, '清冷月夜天空'),
    'QWANTANI_SUNSET_1K':   ('轻量金色日落 1K', 'qwantani_sunset_puresky_1k.hdr',               0.30, '暖色电影日落'),
    'SUNFLOWERS_1K':        ('向日葵晴空 1K',   'sunflowers_puresky_1k.hdr',                    0.24, '明亮自然日光'),
    'OVERCAST':             ('柔云阴天 2K',     'kloppenheim_01_puresky_2k.hdr',                0.34, '均匀低反差天空'),
    'MIDDAY':               ('晴云正午 2K',     'kloppenheim_03_puresky_2k.hdr',                0.26, '通用正午人物照明'),
    'SUNRISE':              ('清柔日出 2K',     'qwantani_sunrise_puresky_2k.hdr',              0.32, '暖边光与冷色补光'),
    'SUNSET':               ('鎏金日落 2K',     'qwantani_sunset_puresky_2k.hdr',               0.30, '柔和金色夕阳'),
    'DUSK':                 ('蓝调黄昏 2K',     'qwantani_dusk_1_puresky_2k.hdr',               0.34, '低反差冷蓝环境'),
    'NIGHT':                ('静谧夜空 2K',     'qwantani_night_puresky_2k.hdr',                0.44, '自然夜空环境'),
}
HDRI_ITEMS = tuple((key, value[0], value[3]) for key, value in HDRI_PRESETS.items())

FRAMING_ITEMS = (
    ('PORTRAIT', '头像', '面部和肩部特写，优先对准五官与眼神光'),
    ('HALF', '半身', '腰部以上构图，优先照亮面颈与上半身'),
    ('FULL', '全身', '完整角色构图，兼顾面部与全身层次'),
)
FRAMING_SCALE = {'PORTRAIT': 0.58, 'HALF': 0.95, 'FULL': 1.55}
FRAMING_AIM_HEIGHT = {'PORTRAIT': 0.82, 'HALF': 0.72, 'FULL': 0.56}


def settings(context):
    return context.scene.htt_environment_assistant


def style(context):
    return STYLES[settings(context).style]


def poll_target(_self, obj):
    return obj.type in {'MESH', 'ARMATURE'}


def target_meshes(context):
    target = settings(context).target
    if not target:
        return tuple(o for o in context.selected_objects if o.type == 'MESH')
    if target.type == 'MESH':
        return (target,)
    return tuple(
        o for o in context.scene.objects if o.type == 'MESH'
        and any(m.type == 'ARMATURE' and m.object == target for m in o.modifiers)
    )


def target_frame(context, framing='HALF'):
    depsgraph = context.evaluated_depsgraph_get()
    evaluated = [obj.evaluated_get(depsgraph) for obj in target_meshes(context)]
    points = [obj.matrix_world @ Vector(corner) for obj in evaluated for corner in obj.bound_box]
    if not points:
        return Vector((0.0, 0.0, 1.25)), 0.85
    low = Vector((min(p.x for p in points), min(p.y for p in points), min(p.z for p in points)))
    high = Vector((max(p.x for p in points), max(p.y for p in points), max(p.z for p in points)))
    height = max(0.25, high.z - low.z)
    aim_ratio = FRAMING_AIM_HEIGHT.get(framing, 0.72)
    focus = Vector(((low.x + high.x) * 0.5, (low.y + high.y) * 0.5, low.z + height * aim_ratio))
    return focus, max(0.20, height * 0.5)


def target_bounds(context):
    focus, half_height = target_frame(context, 'HALF')
    return focus, half_height


def ensure_collection(scene):
    coll = next((c for c in scene.collection.children if c.get(OWNER_KEY) == OWNER_VALUE), None)
    if coll and any(other != scene and coll in tuple(other.collection.children) for other in bpy.data.scenes):
        old = coll
        coll = bpy.data.collections.new(RIG_COLLECTION)
        for key in old.keys():
            coll[key] = old[key]
        for obj in old.objects:
            copy = obj.copy()
            if obj.data:
                copy.data = obj.data.copy()
            coll.objects.link(copy)
        scene.collection.children.unlink(old)
    if coll is None:
        coll = bpy.data.collections.new(RIG_COLLECTION)
        coll[OWNER_KEY] = OWNER_VALUE
    if coll.name not in scene.collection.children:
        scene.collection.children.link(coll)
    return coll


def move_to_collection(obj, coll):
    if not obj.users_collection:
        coll.objects.link(obj)
    elif coll not in obj.users_collection:
        coll.objects.link(obj)
        for old in tuple(obj.users_collection):
            if old != coll:
                old.objects.unlink(obj)


def aim(obj, point):
    obj.rotation_euler = (point - obj.location).to_track_quat('-Z', 'Y').to_euler()


def ensure_light(
    name, role, coll, location, color, energy, size_xy, point,
    light_type='AREA', shape='DISK', spread_deg=110.0, spot=None,
    power_factor=1.0,
):
    obj = next(
        (o for o in coll.objects if o.type == 'LIGHT' and o.get(OWNER_KEY) == OWNER_VALUE and o.get(ROLE_KEY) == role),
        None,
    )
    if obj is None:
        obj = bpy.data.objects.new(name, bpy.data.lights.new(name, 'AREA'))
    move_to_collection(obj, coll)
    obj.data.type = light_type
    obj.data.color = color
    obj.data.energy = energy
    sx, sy = size_xy
    if light_type == 'SPOT':
        angle, blend = spot or (0.64, 0.52)
        obj.data.spot_size = angle
        obj.data.spot_blend = blend
        obj.data.shadow_soft_size = max(0.04, sx * 0.18)
    else:
        obj.data.shape = shape
        if shape == 'RECTANGLE':
            obj.data.size = max(0.05, sx)
            obj.data.size_y = max(0.05, sy)
        else:
            obj.data.size = max(0.05, sx)
        if hasattr(obj.data, 'spread'):
            obj.data.spread = radians(max(15.0, min(180.0, spread_deg)))
    obj.location = location
    obj[OWNER_KEY] = OWNER_VALUE
    obj[ROLE_KEY] = role
    obj['ea_power_factor'] = float(power_factor)
    aim(obj, point)
    return obj


def lighting_basis(scene, focus):
    if scene.camera:
        front = scene.camera.matrix_world.translation - focus
        front.z = 0.0
        if front.length > 1e-6:
            front.normalize()
            return front, front.cross(Vector((0.0, 0.0, 1.0))).normalized()
    return Vector((0.0, -1.0, 0.0)), Vector((1.0, 0.0, 0.0))


def apply_lighting(context):
    s, p, scene = settings(context), style(context), context.scene
    focus, base_scale = target_frame(context, s.framing)
    scale = base_scale * FRAMING_SCALE[s.framing]
    coll = ensure_collection(scene)
    front, right = lighting_basis(scene, focus)
    angle = s.light_rotation
    front, right = front * cos(angle) + right * sin(angle), right * cos(angle) - front * sin(angle)
    z = Vector((0.0, 0.0, 1.0))
    layout_name = p.get('layout', 'CLASSIC')
    layout = LIGHTING_LAYOUTS[layout_name]
    spot_roles = SPOT_LAYOUTS.get(layout_name, {})
    coll['ea_framing'] = s.framing
    coll['ea_light_rotation'] = float(s.light_rotation)
    coll['ea_light_softness'] = float(s.light_softness)
    coll['ea_style'] = s.style

    def place(name, role, color, panel_power, role_ratio=1.0):
        spec = layout[role]
        forward, sideways, height = spec['pos']
        pos = focus + front * (forward * scale) + right * (sideways * scale) + z * (height * scale)
        aim_pt = focus + z * (spec['aim_z'] * scale)
        dist = max(0.25, (pos - aim_pt).length)
        spot = spot_roles.get(role)
        light_type = 'SPOT' if spot else 'AREA'
        # 严格平方反比距离补偿：以 3.2m 为基准，令面板功率直接代表面部真实照度比例。
        dist_factor = (dist / REF_LIGHT_DISTANCE) ** 2
        type_gain = SPOT_ENERGY_GAIN if spot else 1.0
        power_factor = dist_factor * type_gain * role_ratio
        energy = max(0.0, panel_power * power_factor * s.light_strength)
        sx, sy = spec['size']
        size_xy = (sx * scale * s.light_softness, sy * scale * s.light_softness)
        ensure_light(
            name, role, coll, pos, color, energy, size_xy, aim_pt,
            light_type=light_type, shape=spec['shape'],
            spread_deg=spec['spread'], spot=spot, power_factor=power_factor,
        )

    place('EA_主光', 'KEY', p['key_color'], s.key_power, 1.0)
    place('EA_暖色轮廓光', 'RIM_WARM', p['rim_a'], s.rim_power, p.get('rim_a_ratio', 1.0))
    place('EA_冷色轮廓光', 'RIM_COOL', p['rim_b'], s.rim_power, p.get('rim_b_ratio', 0.45))
    place('EA_柔和补光', 'FILL', p['fill_color'], s.fill_power, 1.0)


def lighting_is_applied(scene):
    coll = next((c for c in scene.collection.children if c.get(OWNER_KEY) == OWNER_VALUE), None)
    if coll is None:
        return False
    roles = {
        obj.get(ROLE_KEY) for obj in coll.objects
        if obj.type == 'LIGHT' and obj.get(OWNER_KEY) == OWNER_VALUE
    }
    return {'KEY', 'RIM_WARM', 'RIM_COOL', 'FILL'} <= roles


def best_agx(scene):
    scene.view_settings.view_transform = 'AgX'
    for name in ('AgX - Medium High Contrast', 'Medium High Contrast', 'AgX - High Contrast', 'High Contrast'):
        try:
            scene.view_settings.look = name
            break
        except TypeError:
            pass


def apply_style_scene(context):
    s, p, scene = settings(context), style(context), context.scene
    scene.render.engine = eevee_engine()
    scene.view_settings.exposure = s.exposure
    best_agx(scene)
    world = owned_world(scene, WORLD_PREFIX + p['label'], 'WORLD_STYLE')
    world[OWNER_KEY], world[ROLE_KEY] = OWNER_VALUE, 'WORLD_STYLE'
    ensure_world_nodes(world)
    scene.world = world
    nodes, links = world.node_tree.nodes, world.node_tree.links
    nodes.clear()
    out = nodes.new('ShaderNodeOutputWorld')
    if s.style == 'CRIMSON_STUDIO':
        mix = nodes.new('ShaderNodeMixShader')
        path = nodes.new('ShaderNodeLightPath')
        env = nodes.new('ShaderNodeBackground')
        camera = nodes.new('ShaderNodeBackground')
        env.inputs['Color'].default_value = (0.004, 0.0004, 0.0008, 1.0)
        env.inputs['Strength'].default_value = min(0.025, s.world_strength)
        camera.inputs['Color'].default_value = p['world']
        camera.inputs['Strength'].default_value = max(0.045, s.world_strength)
        links.new(path.outputs['Is Camera Ray'], mix.inputs[0])
        links.new(env.outputs['Background'], mix.inputs[1])
        links.new(camera.outputs['Background'], mix.inputs[2])
        links.new(mix.outputs['Shader'], out.inputs['Surface'])
    else:
        bg = nodes.new('ShaderNodeBackground')
        bg.inputs['Color'].default_value = p['world']
        bg.inputs['Strength'].default_value = s.world_strength
        links.new(bg.outputs['Background'], out.inputs['Surface'])


def hdri_path(s):
    if s.environment_source == 'CUSTOM':
        return bpy.path.abspath(s.custom_hdri_path).strip()
    return os.path.join(HDRI_RESOURCE_DIR, HDRI_PRESETS[s.hdri_preset][1])


def owned_world(scene, name, role):
    world = scene.world
    if world and world.get(OWNER_KEY) == OWNER_VALUE and world.get(ROLE_KEY) == role:
        if world.users > 1:
            world = world.copy()
        world.name = name
        return world
    return bpy.data.worlds.new(name)


def _set_hdri_colorspace(image):
    for cs in ('Linear Rec.709', 'Linear', 'Non-Color'):
        try:
            image.colorspace_settings.name = cs
            return
        except TypeError:
            pass


def apply_world(context):
    s, scene = settings(context), context.scene
    if s.environment_source == 'PROCEDURAL':
        preset, label = WORLD_PRESETS[s.world_preset], WORLD_PRESETS[s.world_preset]['label']
        filepath = ''
    elif s.environment_source == 'BUILTIN':
        preset, label = None, HDRI_PRESETS[s.hdri_preset][0]
        filepath = hdri_path(s)
    else:
        preset, filepath = None, hdri_path(s)
        label = os.path.basename(filepath) or '自定义 HDRI'
    if filepath and (os.path.splitext(filepath)[1].lower() not in {'.hdr', '.exr'} or not os.path.isfile(filepath)):
        raise RuntimeError('HDRI 文件不存在或格式不是 .hdr/.exr')
    image = bpy.data.images.load(filepath, check_existing=True) if filepath else None
    world = owned_world(scene, WORLD_PREFIX + label, 'WORLD_ENVIRONMENT')
    world[OWNER_KEY], world[ROLE_KEY] = OWNER_VALUE, 'WORLD_ENVIRONMENT'
    world['ea_environment_source'] = s.environment_source
    world['ea_environment_identity'] = environment_identity(s)
    ensure_world_nodes(world)
    scene.world = world
    nodes, links = world.node_tree.nodes, world.node_tree.links
    nodes.clear()
    out = nodes.new('ShaderNodeOutputWorld')
    bg = nodes.new('ShaderNodeBackground')
    bg.name = 'EA 环境背景'
    is_sky = bool(preset and preset['kind'] == 'SKY')
    bg.inputs['Strength'].default_value = s.environment_strength * (sky_version_gain() if is_sky else 1.0)
    links.new(bg.outputs['Background'], out.inputs['Surface'])
    if filepath:
        _set_hdri_colorspace(image)
        tex = nodes.new('ShaderNodeTexEnvironment')
        tex.name, tex.label, tex.image = 'EA HDRI 天空球', os.path.basename(filepath), image
        mapping = nodes.new('ShaderNodeMapping')
        mapping.name = 'EA 环境旋转'
        mapping.inputs['Rotation'].default_value[2] = s.environment_rotation
        coord = nodes.new('ShaderNodeTexCoord')
        links.new(coord.outputs['Generated'], mapping.inputs['Vector'])
        links.new(mapping.outputs['Vector'], tex.inputs['Vector'])
        links.new(tex.outputs['Color'], bg.inputs['Color'])
        return world
    if is_sky:
        sky = nodes.new('ShaderNodeTexSky')
        sky.name = 'EA 程序天空'
        sky.sky_type = physical_sky_type()
        sky.sun_elevation, sky.sun_rotation = preset['elevation'], preset['rotation'] + s.environment_rotation
        sky.air_density = preset['air']
        if hasattr(sky, 'aerosol_density'):
            sky.aerosol_density = preset['dust']
        else:
            sky.dust_density = preset['dust']
        sky.ozone_density = preset['ozone']
        links.new(sky.outputs['Color'], bg.inputs['Color'])
        return world
    coord = nodes.new('ShaderNodeTexCoord')
    separate = nodes.new('ShaderNodeSeparateXYZ')
    remap = nodes.new('ShaderNodeMapRange')
    remap.inputs['From Min'].default_value, remap.inputs['From Max'].default_value = -1.0, 1.0
    ramp = nodes.new('ShaderNodeValToRGB')
    ramp.color_ramp.elements[0].color, ramp.color_ramp.elements[1].color = preset['bottom'], preset['top']
    middle = ramp.color_ramp.elements.new(0.52)
    middle.color = preset['horizon']
    links.new(coord.outputs['Generated'], separate.inputs['Vector'])
    links.new(separate.outputs['Z'], remap.inputs['Value'])
    links.new(remap.outputs['Result'], ramp.inputs['Fac'])
    if preset['kind'] == 'SPACE':
        mapping = nodes.new('ShaderNodeMapping')
        mapping.name = 'EA 环境旋转'
        mapping.inputs['Rotation'].default_value[2] = s.environment_rotation
        voronoi = nodes.new('ShaderNodeTexVoronoi')
        voronoi.inputs['Scale'].default_value = 260.0
        star_ramp = nodes.new('ShaderNodeValToRGB')
        star_ramp.color_ramp.elements[0].position = 0.0
        star_ramp.color_ramp.elements[0].color = (1.0, 0.98, 0.94, 1.0)
        star_ramp.color_ramp.elements[1].position = 0.055
        star_ramp.color_ramp.elements[1].color = (0.0, 0.0, 0.0, 1.0)
        mix = nodes.new('ShaderNodeMix')
        mix.data_type = 'RGBA'
        mix.blend_type = 'ADD'
        mix.inputs['Factor'].default_value = 0.75
        links.new(coord.outputs['Generated'], mapping.inputs['Vector'])
        links.new(mapping.outputs['Vector'], voronoi.inputs['Vector'])
        links.new(voronoi.outputs['Distance'], star_ramp.inputs['Fac'])
        links.new(ramp.outputs['Color'], mix.inputs[6])
        links.new(star_ramp.outputs['Color'], mix.inputs[7])
        links.new(mix.outputs[2], bg.inputs['Color'])
    else:
        links.new(ramp.outputs['Color'], bg.inputs['Color'])
    return world


def load_style_values(s):
    global _LIGHT_UPDATE_GUARD
    p = STYLES[s.style]
    _LIGHT_UPDATE_GUARD = True
    try:
        s.key_power, s.rim_power, s.fill_power = p['key_power'], p['rim_power'], p['fill_power']
        s.world_strength, s.exposure = p['world_strength'], p['exposure']
    finally:
        _LIGHT_UPDATE_GUARD = False


def environment_source_is_valid(s):
    if s.environment_source == 'PROCEDURAL':
        return True
    path = hdri_path(s)
    return bool(path and os.path.isfile(path) and os.path.splitext(path)[1].lower() in {'.hdr', '.exr'})


def environment_world_matches(s, world):
    return bool(
        world and world.node_tree and world.get(OWNER_KEY) == OWNER_VALUE
        and world.get(ROLE_KEY) == 'WORLD_ENVIRONMENT'
        and world.get('ea_environment_source') == s.environment_source
        and world.get('ea_environment_identity') == environment_identity(s)
    )


def environment_identity(s):
    if s.environment_source == 'PROCEDURAL':
        return s.world_preset
    if s.environment_source == 'BUILTIN':
        return s.hdri_preset
    return bpy.path.abspath(s.custom_hdri_path).strip()


def sync_environment_live(self, context, rebuild=False):
    global _WORLD_UPDATE_GUARD
    if _WORLD_UPDATE_GUARD:
        return
    scene = getattr(context, 'scene', None)
    if not scene:
        return
    world = scene.world
    if rebuild or not environment_world_matches(self, world):
        if not environment_source_is_valid(self):
            return
        _WORLD_UPDATE_GUARD = True
        try:
            world = apply_world(context)
        finally:
            _WORLD_UPDATE_GUARD = False
    if world.users > 1:
        world = world.copy()
        scene.world = world
    nodes = world.node_tree.nodes
    background = nodes.get('EA 环境背景') or next((n for n in nodes if n.type == 'BACKGROUND'), None)
    sky = nodes.get('EA 程序天空')
    if background:
        gain = sky_version_gain() if (sky and self.environment_source == 'PROCEDURAL') else 1.0
        background.inputs['Strength'].default_value = self.environment_strength * gain
    mapping = nodes.get('EA 环境旋转')
    if mapping:
        mapping.inputs['Rotation'].default_value[2] = self.environment_rotation
    if sky and self.environment_source == 'PROCEDURAL':
        preset = WORLD_PRESETS.get(self.world_preset)
        if preset and preset.get('kind') == 'SKY':
            sky.sun_rotation = preset['rotation'] + self.environment_rotation


def update_environment_live(self, context):
    sync_environment_live(self, context)


def update_world(self, context):
    global _WORLD_UPDATE_GUARD
    if _WORLD_UPDATE_GUARD:
        return
    _WORLD_UPDATE_GUARD = True
    try:
        self.environment_strength = WORLD_PRESETS[self.world_preset]['strength']
    finally:
        _WORLD_UPDATE_GUARD = False
    sync_environment_live(self, context, rebuild=True)


def update_hdri(self, context):
    global _WORLD_UPDATE_GUARD
    if _WORLD_UPDATE_GUARD:
        return
    _WORLD_UPDATE_GUARD = True
    try:
        self.environment_strength = HDRI_PRESETS[self.hdri_preset][2]
    finally:
        _WORLD_UPDATE_GUARD = False
    sync_environment_live(self, context, rebuild=True)


def update_environment_source(self, context):
    sync_environment_live(self, context, rebuild=True)


def update_custom_hdri(self, context):
    if self.environment_source == 'CUSTOM':
        sync_environment_live(self, context, rebuild=True)


def update_lighting_live(self, context):
    if _LIGHT_UPDATE_GUARD:
        return
    scene = getattr(context, 'scene', None)
    if not scene:
        return
    if lighting_is_applied(scene) and target_meshes(context):
        scene.view_settings.exposure = self.exposure
        apply_lighting(context)


def update_exposure(self, context):
    if not _LIGHT_UPDATE_GUARD:
        scene = self.id_data
        if lighting_is_applied(scene):
            scene.view_settings.exposure = self.exposure


def _apply_power_only(scene, s):
    coll = next((c for c in scene.collection.children if c.get(OWNER_KEY) == OWNER_VALUE), None)
    lights = {o.get(ROLE_KEY): o for o in coll.objects if o.type == 'LIGHT'} if coll else {}
    if not all(role in lights for role in ('KEY', 'RIM_WARM', 'RIM_COOL', 'FILL')):
        return False
    coll = ensure_collection(scene)
    lights = {o.get(ROLE_KEY): o for o in coll.objects if o.type == 'LIGHT'}
    p = STYLES.get(s.style, STYLES['FIGURE_SOFTBOX'])
    fallback_ratios = {
        'KEY': 1.0,
        'RIM_WARM': p.get('rim_a_ratio', 1.0),
        'RIM_COOL': p.get('rim_b_ratio', 0.45),
        'FILL': 1.0,
    }
    for role, panel_power in (
        ('KEY', s.key_power),
        ('RIM_WARM', s.rim_power),
        ('RIM_COOL', s.rim_power),
        ('FILL', s.fill_power),
    ):
        light_obj = lights[role]
        factor = float(light_obj.get('ea_power_factor', fallback_ratios[role]))
        light_obj.data.energy = max(0.0, panel_power * factor * s.light_strength)
    return True


def update_light_power(self, context):
    if _LIGHT_UPDATE_GUARD:
        return
    _apply_power_only(self.id_data, self)


def update_style_category(self, _context):
    choices = [key for key in STYLES if PRESET_CATEGORY.get(key) == self.style_category]
    if choices:
        # 切换分类时先安全归零至新分类首项，避免动态枚举越界触发 RNA 警告。
        try:
            current = self.style
        except TypeError:
            current = None
        if current not in choices:
            self.style = choices[0]


def update_style_live(self, context):
    # 预设菜单只负责挑选；仅显式应用或开启预览时才改动场景。
    if _LIGHT_UPDATE_GUARD or not self.live_preview:
        return
    load_style_values(self)
    if target_meshes(context):
        apply_lighting(context)
        context.scene.view_settings.exposure = self.exposure


def update_animation_frame(scene, _depsgraph=None):
    """把可动画的面板参数同步到实际灯组，供播放、拖帧与渲染使用。"""
    s = getattr(scene, 'htt_environment_assistant', None)
    if not s or not lighting_is_applied(scene):
        return
    try:
        scene.view_settings.exposure = s.exposure
        coll = next((c for c in scene.collection.children if c.get(OWNER_KEY) == OWNER_VALUE), None)
        geo_changed = (
            coll is None
            or coll.get('ea_framing') != s.framing
            or coll.get('ea_style') != s.style
            or abs(float(coll.get('ea_light_rotation', 0.0)) - float(s.light_rotation)) > 1e-5
            or abs(float(coll.get('ea_light_softness', 1.0)) - float(s.light_softness)) > 1e-5
        )
        if geo_changed and target_meshes(bpy.context):
            apply_lighting(bpy.context)
        else:
            _apply_power_only(scene, s)
    except (ReferenceError, RuntimeError):
        pass


class EA_Settings(bpy.types.PropertyGroup):
    target: PointerProperty(name='人物定位目标', type=bpy.types.Object, poll=poll_target)
    live_preview: bpy.props.BoolProperty(name='切换预设时实时预览', default=False)
    style_category: EnumProperty(name='预设分类', items=STYLE_CATEGORY_ITEMS, default='PORTRAIT', update=update_style_category)
    style: EnumProperty(name='灯光预设', items=style_items_for_category, update=update_style_live)
    framing: EnumProperty(name='灯光构图', items=FRAMING_ITEMS, default='HALF', update=update_lighting_live)
    light_strength: FloatProperty(name='灯光总强度', default=1.0, min=0.0, max=5.0, update=update_light_power)
    light_rotation: FloatProperty(name='灯组旋转', subtype='ANGLE', default=0.0, min=-6.283185, max=6.283185, update=update_lighting_live)
    light_softness: FloatProperty(name='灯光柔和度', default=1.0, min=0.25, max=3.0, update=update_lighting_live)
    key_power: FloatProperty(name='主光', default=128.0, min=0.0, max=10000.0, update=update_light_power)
    rim_power: FloatProperty(name='轮廓光', default=78.0, min=0.0, max=10000.0, update=update_light_power)
    fill_power: FloatProperty(name='补光', default=36.0, min=0.0, max=10000.0, update=update_light_power)
    world_strength: FloatProperty(name='环境强度', default=0.05, min=0.0, max=5.0)
    exposure: FloatProperty(name='曝光', default=0.0, min=-10.0, max=10.0, update=update_exposure)
    environment_source: EnumProperty(name='环境来源', items=(
        ('PROCEDURAL', '程序化', '无需图片文件'),
        ('BUILTIN', '内置 HDRI', '使用随插件提供的15张HDR'),
        ('CUSTOM', '自定义', '选择磁盘HDR/EXR'),
    ), default='PROCEDURAL', update=update_environment_source)
    world_preset: EnumProperty(name='程序化环境', items=WORLD_ITEMS, default='SOFTBOX_WHITE', update=update_world)
    hdri_preset: EnumProperty(name='天空球', items=HDRI_ITEMS, default='STUDIO_SMALL_1K', update=update_hdri)
    custom_hdri_path: StringProperty(name='HDRI 文件', subtype='FILE_PATH', update=update_custom_hdri)
    environment_strength: FloatProperty(name='环境亮度', default=0.26, min=0.0, max=8.0, update=update_environment_live)
    environment_rotation: FloatProperty(name='水平旋转', subtype='ANGLE', default=0.0, min=-6.283185, max=6.283185, update=update_environment_live)
    report: StringProperty(default='尚未检查')


class EA_OT_set_target(bpy.types.Operator):
    bl_idname = 'htt_environment.set_target'
    bl_label = '使用当前选择'
    bl_description = '把当前活动网格或骨架设为灯光定位目标，不修改模型'
    def execute(self, context):
        obj = context.active_object
        if not obj or obj.type not in {'MESH', 'ARMATURE'}:
            self.report({'WARNING'}, '请选择人物网格或骨架')
            return {'CANCELLED'}
        settings(context).target = obj
        self.report({'INFO'}, '人物目标已指定；尚未应用或移动灯光')
        return {'FINISHED'}


class EA_OT_load_style(bpy.types.Operator):
    bl_idname = 'htt_environment.load_style'
    bl_label = '载入风格数值'
    bl_description = '载入所选环境风格的灯光、背景和曝光推荐值'
    def execute(self, context):
        s = settings(context)
        load_style_values(s)
        update_lighting_live(s, context)
        return {'FINISHED'}


class EA_OT_apply_style(bpy.types.Operator):
    bl_idname = 'htt_environment.apply_style'
    bl_label = '应用环境风格'
    bl_description = '建立环境背景与四盏人物灯光；不修改人物材质、相机或后期'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        if not target_meshes(context):
            self.report({'WARNING'}, '请先指定人物目标或选择人物网格')
            return {'CANCELLED'}
        s = settings(context)
        load_style_values(s)
        apply_style_scene(context)
        apply_lighting(context)
        self.report({'INFO'}, '环境风格已应用')
        return {'FINISHED'}


class EA_OT_apply_world(bpy.types.Operator):
    bl_idname = 'htt_environment.apply_world'
    bl_label = '应用世界环境'
    bl_description = '为当前场景建立独立World；保留原World数据块'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        try:
            apply_world(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, '世界环境已应用')
        return {'FINISHED'}


class EA_OT_apply_lighting(bpy.types.Operator):
    bl_idname = 'htt_environment.apply_lighting'
    bl_label = '应用灯光'
    bl_description = '确认当前预设，为指定人物建立或更新主光、补光和两盏轮廓光'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        if not target_meshes(context):
            self.report({'WARNING'}, '请先指定人物目标或选择人物网格')
            return {'CANCELLED'}
        s = settings(context)
        load_style_values(s)
        apply_lighting(context)
        context.scene.view_settings.exposure = s.exposure
        self.report({'INFO'}, '已确认并应用灯光预设')
        return {'FINISHED'}


class EA_OT_keyframe_all(bpy.types.Operator):
    bl_idname = 'htt_environment.keyframe_all'
    bl_label = '整组插入关键帧'
    bl_description = '为总强度、灯位旋转、柔和度、各灯功率和曝光在当前帧插入关键帧'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        if not lighting_is_applied(context.scene):
            self.report({'WARNING'}, '请先确认并应用灯光')
            return {'CANCELLED'}
        path = 'htt_environment_assistant.'
        for prop in ('light_strength', 'light_rotation', 'light_softness', 'key_power', 'rim_power', 'fill_power', 'exposure'):
            context.scene.keyframe_insert(data_path=path + prop, frame=context.scene.frame_current, group='环境助手灯光')
        self.report({'INFO'}, '整组灯光参数已插入关键帧')
        return {'FINISHED'}


class EA_OT_delete_keyframe_all(bpy.types.Operator):
    bl_idname = 'htt_environment.delete_keyframe_all'
    bl_label = '删除当前帧关键帧'
    bl_description = '删除环境助手灯光参数在当前帧的关键帧'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        path = 'htt_environment_assistant.'
        removed = 0
        for prop in ('light_strength', 'light_rotation', 'light_softness', 'key_power', 'rim_power', 'fill_power', 'exposure'):
            removed += bool(context.scene.keyframe_delete(data_path=path + prop, frame=context.scene.frame_current))
        self.report({'INFO'}, f'已删除{removed}条当前帧关键帧')
        return {'FINISHED'}


class EA_OT_check(bpy.types.Operator):
    bl_idname = 'htt_environment.check'
    bl_label = '检查配置'
    bl_description = '只读检查目标、内置HDR与插件灯光，不修改场景'
    def execute(self, context):
        s = settings(context)
        missing = [value[1] for value in HDRI_PRESETS.values() if not os.path.isfile(os.path.join(HDRI_RESOURCE_DIR, value[1]))]
        lights = [o for o in context.scene.objects if o.type == 'LIGHT' and o.get(OWNER_KEY) == OWNER_VALUE]
        lines = []
        lines.append('[通过] 人物定位目标已指定' if s.target else '[警告] 尚未指定人物定位目标\n[处理] 在顶部选择人物网格或骨架')
        lines.append(f'[通过] {len(HDRI_PRESETS)}个内置HDR完整' if not missing else f'[严重] 缺少{len(missing)}个HDR\n[处理] 重新安装完整插件包')
        lines.append(f'[通过] 已建立{len(lights)}盏环境助手灯光' if lights else '[提示] 尚未建立插件灯光\n[处理] 指定人物后在灯光预设中点击确认并应用')
        vt = context.scene.view_settings.view_transform
        if vt == 'AgX':
            lines.append(f'[通过] 当前色彩管理为 AgX（{context.scene.view_settings.look}）')
        else:
            lines.append(f'[提示] 当前色彩管理为 {vt}\n[处理] 写实预设按 AgX 标定，若画面偏亮可在色彩管理切换 AgX 或下调灯光总强度')
        s.report = '\n'.join(lines)
        return {'FINISHED'}


class EA_OT_clear(bpy.types.Operator):
    bl_idname = 'htt_environment.clear_lights'
    bl_label = '移除插件灯光'
    bl_description = '移除当前场景的环境助手灯光；跨场景共享灯组仅从当前场景解除链接；不删除用户灯光和World'
    bl_options = {'REGISTER', 'UNDO'}
    def execute(self, context):
        removed = 0
        for obj in tuple(context.scene.objects):
            if obj.get(OWNER_KEY) == OWNER_VALUE and obj.type == 'LIGHT':
                if any(other != context.scene and obj.name in other.objects for other in bpy.data.scenes):
                    for coll in tuple(obj.users_collection):
                        if coll in tuple(context.scene.collection.children) and coll.get(OWNER_KEY) == OWNER_VALUE:
                            context.scene.collection.children.unlink(coll)
                else:
                    data = obj.data
                    bpy.data.objects.remove(obj, do_unlink=True)
                    if data.users == 0:
                        bpy.data.lights.remove(data)
                removed += 1
        for coll in tuple(context.scene.collection.children):
            if coll.get(OWNER_KEY) == OWNER_VALUE and not coll.objects:
                bpy.data.collections.remove(coll)
        self.report({'INFO'}, f'已移除{removed}盏插件灯光')
        return {'FINISHED'}


class EA_PT_main(bpy.types.Panel):
    bl_label = '环境助手'
    bl_idname = 'EA_PT_main'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    def draw(self, context):
        s, layout = settings(context), self.layout
        layout.prop(s, 'target')
        layout.operator('htt_environment.set_target', icon='EYEDROPPER')


class EA_PT_footer(bpy.types.Panel):
    bl_label = ''
    bl_idname = 'EA_PT_footer'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    bl_parent_id = 'EA_PT_main'
    bl_options = {'HIDE_HEADER'}
    def draw(self, context):
        row = self.layout.row()
        row.label(text=f'© 2026 huatiti（Environment Assistant v{VERSION}）')


class EA_PT_style(bpy.types.Panel):
    bl_label = '1. 灯光预设'
    bl_idname = 'EA_PT_style'
    bl_parent_id = 'EA_PT_main'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    bl_options = {'DEFAULT_CLOSED'}
    def draw(self, context):
        s, layout = settings(context), self.layout
        layout.prop(s, 'style_category', text='分类')
        layout.prop(s, 'style')
        layout.label(text=style(context)['description'])
        layout.prop(s, 'live_preview')
        row = layout.row()
        row.enabled = bool(s.target or any(o.type == 'MESH' for o in context.selected_objects))
        row.operator('htt_environment.apply_lighting', text='确认并应用灯光', icon='LIGHT_AREA')
        if lighting_is_applied(context.scene):
            layout.label(text='灯组已建立；参数可实时微调', icon='CHECKMARK')
        elif s.target:
            layout.label(text='选好预设后点击“确认并应用灯光”', icon='INFO')
        else:
            layout.label(text='先在顶部指定人物，再点击“应用灯光”', icon='ERROR')


class EA_PT_world(bpy.types.Panel):
    bl_label = '2. 世界环境'
    bl_idname = 'EA_PT_world'
    bl_parent_id = 'EA_PT_main'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    bl_options = {'DEFAULT_CLOSED'}
    def draw(self, context):
        s, layout = settings(context), self.layout
        layout.prop(s, 'environment_source', expand=True)
        if s.environment_source == 'PROCEDURAL':
            layout.prop(s, 'world_preset')
        elif s.environment_source == 'BUILTIN':
            layout.prop(s, 'hdri_preset')
            layout.label(text=HDRI_PRESETS[s.hdri_preset][3])
            layout.label(text='内置HDR：Poly Haven 免费素材（CC0）', icon='INFO')
        else:
            layout.prop(s, 'custom_hdri_path')
        row = layout.row(align=True)
        row.prop(s, 'environment_strength')
        row.prop(s, 'environment_rotation', text='旋转')
        if s.environment_source == 'CUSTOM' and not environment_source_is_valid(s):
            layout.label(text='请选择有效的 .hdr 或 .exr 文件', icon='ERROR')
        elif environment_world_matches(s, context.scene.world):
            layout.label(text='当前环境已启用；亮度和旋转为实时更新', icon='CHECKMARK')
        else:
            layout.label(text='选择环境或调节参数后会自动建立', icon='INFO')


class EA_PT_lighting(bpy.types.Panel):
    bl_label = '3. 灯光微调'
    bl_idname = 'EA_PT_lighting'
    bl_parent_id = 'EA_PT_main'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    bl_options = {'DEFAULT_CLOSED'}
    def draw(self, context):
        s, layout = settings(context), self.layout
        layout.label(text='参数可逐项按 I 插帧；也可一键记录整组', icon='INFO')
        layout.prop(s, 'framing', expand=True)
        layout.prop(s, 'light_strength')
        row = layout.row(align=True); row.prop(s, 'light_rotation'); row.prop(s, 'light_softness')
        row = layout.row(align=True); row.prop(s, 'key_power'); row.prop(s, 'rim_power')
        layout.prop(s, 'fill_power')
        layout.prop(s, 'exposure')
        row = layout.row(align=True)
        row.operator('htt_environment.keyframe_all', text='整组插入关键帧', icon='KEYFRAME')
        row.operator('htt_environment.delete_keyframe_all', text='删除当前帧', icon='KEY_DEHLT')
        if lighting_is_applied(context.scene):
            layout.label(text='灯组参数随时间轴播放与渲染更新', icon='CHECKMARK')
        else:
            layout.label(text='先在“灯光预设”中确认并应用灯光', icon='INFO')


class EA_PT_check(bpy.types.Panel):
    bl_label = '4. 检查与清理'
    bl_idname = 'EA_PT_check'
    bl_parent_id = 'EA_PT_main'
    bl_space_type, bl_region_type, bl_category = 'VIEW_3D', 'UI', '环境助手'
    bl_options = {'DEFAULT_CLOSED'}
    def draw(self, context):
        s, layout = settings(context), self.layout
        row = layout.row(align=True)
        row.operator('htt_environment.check', icon='VIEWZOOM')
        row.operator('htt_environment.clear_lights', icon='TRASH')
        for line in s.report.splitlines():
            layout.label(text=line)


CLASSES = (
    EA_Settings, EA_OT_set_target, EA_OT_load_style, EA_OT_apply_style,
    EA_OT_apply_world, EA_OT_apply_lighting, EA_OT_keyframe_all, EA_OT_delete_keyframe_all, EA_OT_check, EA_OT_clear,
    EA_PT_main, EA_PT_style, EA_PT_world, EA_PT_lighting, EA_PT_check, EA_PT_footer,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.htt_environment_assistant = PointerProperty(type=EA_Settings)
    if update_animation_frame not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(update_animation_frame)


def unregister():
    if update_animation_frame in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(update_animation_frame)
    if hasattr(bpy.types.Scene, 'htt_environment_assistant'):
        del bpy.types.Scene.htt_environment_assistant
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == '__main__':
    register()

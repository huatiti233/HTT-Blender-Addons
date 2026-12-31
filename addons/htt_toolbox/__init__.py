bl_info = {
    "name": "HTT 工具箱 (HTT Toolbox)",
    "author": "huatiti",
    "version": (1, 10, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > htt工具箱",
    "description": "渲染测试、动画帧率转换、阴影检查、灯光对准、高光处理与贴地工具箱",
    "category": "3D View",
}

import math
import os
import re
import sys
import struct
import threading
import hashlib
import statistics
import tempfile
from array import array

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList
from mathutils import Matrix
from . import aim, ground, lighting, light_preview, sequence_check


ADDON_VERSION = "1.10.0"

_SHADOW_FIX_BACKUP = {}


def _eevee_engine():
    return 'BLENDER_EEVEE' if bpy.app.version >= (5, 0, 0) else 'BLENDER_EEVEE_NEXT'


def _compositor_tree(scene, create=False):
    if hasattr(scene, 'compositing_node_group'):
        tree = scene.compositing_node_group
        if tree is None and create:
            tree = bpy.data.node_groups.new(f"{scene.name} 合成器", 'CompositorNodeTree')
            scene.compositing_node_group = tree
        return tree
    if create:
        scene.use_nodes = True
    return getattr(scene, 'node_tree', None)


def _frame_ranges(frames):
    """Turn frame numbers into compact text such as 1-4, 8, 12-15."""
    values = sorted(set(frames))
    if not values:
        return "无"
    ranges = []
    start = previous = values[0]
    for frame in values[1:]:
        if frame == previous + 1:
            previous = frame
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = frame
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ", ".join(ranges)


class HTT_AnimationTarget(PropertyGroup):
    object_name: StringProperty(name="对象")
    object_type: StringProperty(name="类型")
    reason: StringProperty(name="检测结果")
    enabled: BoolProperty(
        name="补帧",
        description="将这个对象及其对象数据、形态键的活动动作转换到目标帧率",
        default=True,
    )
    bake_first: BoolProperty(
        name="先烘焙",
        description="先按原时间轴逐帧记录可视变换，再放大时间；适合约束、驱动、NLA 或断续关键帧，但会增加大量关键帧",
        default=False,
    )


class HTT_ToolboxSettings(PropertyGroup):
    aim_part: EnumProperty(
        name="对准位置",
        description="在物体模式同时选择灯和人物，选择灯光朝向的部位",
        items=(
            ('UPPER', "上半身", "优先胸部或上半身骨，找不到则按高度估算"),
            ('CENTER', "整体中心", "对准当前帧人物或网格中央"),
            ('HEAD', "头部", "优先头骨，找不到则按高度估算"),
            ('BONE', "活动骨骼", "先在姿态模式点选目标骨骼，回物体模式再加选灯光"),
        ),
        default='UPPER',
    )
    ground_height: FloatProperty(name="地面高度", description="水平地面在世界坐标中的 Z 高度",
                                 default=0, subtype='DISTANCE', precision=4)
    ground_part: EnumProperty(
        name="接触位置",
        items=(
            ('AUTO', "自动识别脚底", "识别脚踝和脚趾骨的蒙皮顶点，未找到时用可见模型最低点"),
            ('ALL', "模型最低点", "使用可见网格的实际最低点，包含衣物和道具"),
        ),
        default='AUTO',
    )
    ground_status: StringProperty(name="贴地结果", options={'SKIP_SAVE'})
    fan_spread_angle: FloatProperty(
        name="展开总角度",
        description="第一根扇骨保持闭合姿态，其余扇骨在此角度范围内均匀展开；输入负数可反向展开",
        subtype='ANGLE',
        default=math.radians(120.0),
        min=math.radians(-360.0),
        max=math.radians(360.0),
    )
    fan_rotation_axis: EnumProperty(
        name="扇骨局部轴",
        description="绕每根扇骨自身的哪个局部轴展开；常见扇骨绑定通常使用局部 Z 轴",
        items=(
            ('X', "X", "绕扇骨局部 X 轴旋转"),
            ('Y', "Y", "绕扇骨局部 Y 轴旋转"),
            ('Z', "Z", "绕扇骨局部 Z 轴旋转"),
        ),
        default='Z',
    )
    fan_reverse_order: BoolProperty(
        name="反转扇骨顺序",
        description="反转按骨骼名称数字排序后的扇骨顺序；展开交叉时可切换此项后重试",
        default=False,
    )
    render_test_mode: EnumProperty(
        name="测试方式",
        items=(
            ('SINGLE', "单帧", "渲染指定一帧 PNG 图片"),
            ('RANGE', "帧范围", "渲染指定范围的 PNG 序列或 MOV 视频"),
        ),
        default='SINGLE',
    )
    render_output_dir: StringProperty(
        name="输出目录", subtype='DIR_PATH', default="//htt_render_test/",
        options={'PATH_SUPPORTS_BLEND_RELATIVE'} if bpy.app.version >= (4, 5, 0) else set(),
    )
    render_auto_open_folder: BoolProperty(
        name="渲染完成后打开文件夹",
        description="单帧或范围测试成功并等待后处理结束后，打开本次实际输出目录。后台模式不弹出窗口",
        default=False,
    )
    render_test_frame: IntProperty(name="测试帧", default=1, min=0)
    render_range_start: IntProperty(name="起始帧", default=1, min=0)
    render_range_end: IntProperty(name="结束帧", default=10, min=0)
    render_range_format: EnumProperty(
        name="范围格式",
        items=(
            ('PNG', "PNG 序列", "每帧输出一张 PNG 图片"),
            ('MOV', "MOV 视频", "输出 H.264 编码的 QuickTime MOV 视频"),
        ),
        default='PNG',
    )
    render_test_status: StringProperty(name="渲染状态", default="就绪")
    png_check_report: StringProperty(name="序列检查结果", default="", options={'SKIP_SAVE'})
    png_check_source: StringProperty(name="上次检查目录", default="", options={'SKIP_SAVE'})
    png_mov_source_dir: StringProperty(
        name="PNG 序列目录",
        description="选择存放同一段 PNG 序列的文件夹；插件会读取该文件夹内全部 PNG 并按文件名中的数字自然排序",
        subtype='DIR_PATH',
        default="",
    )
    png_mov_output_path: StringProperty(
        name="MOV 输出文件",
        description="输出的 QuickTime MOV 文件路径；未填写 .mov 扩展名时会自动补全",
        subtype='FILE_PATH',
        default="//htt_png_sequence.mov",
    )
    png_mov_fps: IntProperty(
        name="帧率",
        description="生成视频的每秒帧数，应与原动画渲染时使用的帧率一致",
        default=30,
        min=1,
        max=240,
    )
    png_mov_scale: EnumProperty(
        name="输出尺寸",
        description="以第一张 PNG 的分辨率为基准缩放；编码需要时会自动调整为偶数尺寸",
        items=(
            ('100', "100%", "保持 PNG 原始分辨率"),
            ('75', "75%", "输出原分辨率的 75%"),
            ('50', "50%", "输出原分辨率的 50%"),
            ('25', "25%", "输出原分辨率的 25%"),
        ),
        default='100',
    )
    png_mov_codec: EnumProperty(
        name="视频编码",
        description="PNG 原样封装保留原始像素、透明通道及位深；H.264/MPEG-4 为有损兼容模式",
        items=(
            ('PNG', "PNG 原样无损（推荐）", "直接封装原 PNG，不调色、不重编码；文件较大，播放器需支持 PNG MOV"),
            ('H264', "H.264（有损）", "兼容性好、体积较小，适合预览和交付"),
            ('MPEG4', "MPEG-4", "旧式 MPEG-4 编码，通常仅在兼容需求下使用"),
        ),
        default='PNG',
    )
    png_mov_quality: EnumProperty(
        name="输出质量",
        description="质量越高，文件通常越大；高质量适合最终输出，中等质量适合快速预览",
        items=(
            ('PERC_LOSSLESS', "高码率（仍有损）", "不保证像素一致；需要无损请选择 PNG 编码"),
            ('HIGH', "高质量（推荐）", "高画质与体积的平衡"),
            ('MEDIUM', "中等质量", "体积更小，适合预览"),
        ),
        default='HIGH',
    )
    png_mov_missing_mode: EnumProperty(
        name="缺帧处理",
        description="文件编号不连续时如何处理缺少的帧",
        items=(
            ('COMPACT', "跳过缺号", "忽略编号空缺，把现有 PNG 连续组成视频"),
            ('HOLD', "保持上一帧", "编号空缺期间重复上一张 PNG，保留原时间长度"),
        ),
        default='COMPACT',
    )
    png_mov_background: FloatVectorProperty(
        name="透明区域背景",
        description="MOV 不保留 PNG 透明通道时，用此颜色填充透明区域",
        subtype='COLOR',
        size=3,
        min=0.0,
        max=1.0,
        default=(0.0, 0.0, 0.0),
    )
    png_mov_overwrite: BoolProperty(
        name="允许覆盖已有文件",
        description="输出路径已存在时允许直接覆盖；关闭时插件会停止并提示更换文件名",
        default=False,
    )
    png_mov_status: StringProperty(name="转换状态", default="")
    animation_source_fps: IntProperty(
        name="原帧率",
        description="当前动画制作时使用的帧率，例如 30 FPS",
        default=30,
        min=1,
        max=240,
    )
    animation_target_fps: IntProperty(
        name="目标帧率",
        description="转换后的输出帧率，例如 60 FPS；时长保持不变",
        default=60,
        min=1,
        max=240,
    )
    animation_targets: CollectionProperty(type=HTT_AnimationTarget)
    animation_target_index: IntProperty(default=0)
    animation_scale_scene: BoolProperty(
        name="同步场景范围与标记",
        description="同步扩大场景起止帧、预览范围和时间标记，并把场景 FPS 改成目标帧率",
        default=True,
    )
    animation_status: StringProperty(name="转换状态", default="尚未扫描")
    shadow_check_start: IntProperty(name="起始帧", default=1, min=0)
    shadow_check_end: IntProperty(name="结束帧", default=250, min=0)
    shadow_check_quality: EnumProperty(
        name="检查精度",
        description="快速用 25% 分辨率，标准用 50%，最终确认用项目完整分辨率；超长范围自动抽样",
        items=(
            ('QUICK', "快速", "25% 分辨率，最多 60 帧；只用于初筛"),
            ('STANDARD', "标准", "50% 分辨率，最多 120 帧；兼顾速度与画面代表性"),
            ('FINAL', "最终", "使用项目完整分辨率，最多 240 帧；用于确认最终渲染风险"),
        ),
        default='STANDARD',
    )
    shadow_flicker_sensitivity: FloatProperty(
        name="闪烁敏感度",
        description="越小越容易报告画面暗部突变；0.06 是建议起点，不代表绝对正确",
        default=0.06,
        min=0.01,
        max=0.30,
        subtype='FACTOR',
    )
    shadow_check_report: StringProperty(name="阴影检查结果", default="")
    shadow_check_status: StringProperty(name="检查状态", default="")
    shadow_resolution_target: EnumProperty(
        name="目标分辨率",
        description="降低全局阴影贴图分辨率以减轻 Shadow Pool 压力",
        items=(
            ('0.75', "75%", "轻度降低，建议先尝试"),
            ('0.50', "50%", "中度降低，阴影边缘可能变软"),
            ('0.25', "25%", "大幅降低，仅在容量压力严重时使用"),
        ),
        default='0.75',
    )


def _natural_filename_key(name):
    return [int(part) if part.isdecimal() else part.lower() for part in re.split(r'(\d+)', name)]


def _png_frame_number(name):
    match = re.search(r'(\d+)(?=\.png$)', name, re.IGNORECASE)
    return int(match.group(1)) if match else None


class HTT_OT_png_sequence_to_mov(Operator):
    bl_idname = "htt_toolbox.png_sequence_to_mov"
    bl_label = "PNG 序列转 MOV"
    bl_description = "按数字顺序把 PNG 原样封装为无损 MOV，保留像素、透明及位深，不调色、不修改当前工程；兼容编码为有损"

    def modal(self, context, event):
        if event.type == 'ESC':
            self._mux_cancel.set()
            return {'RUNNING_MODAL'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        settings = self._mux_settings
        if self._mux_thread.is_alive():
            settings.png_mov_status = ("正在取消并清理…" if self._mux_cancel.is_set()
                else f"正在无损封装 {self._mux_progress[0]}/{self._mux_count} 帧；Esc 取消")
            return {'RUNNING_MODAL'}
        context.window_manager.event_timer_remove(self._mux_timer)
        if self._mux_error:
            settings.png_mov_status = "已取消" if self._mux_cancel.is_set() else "转换失败"
            self.report({'WARNING'}, self._mux_error[0])
            return {'CANCELLED'}
        settings.png_mov_status = f"无损完成：{self._mux_count} 帧；原 PNG 数据未改变"
        self.report({'INFO'}, f"PNG 原样无损 MOV 已完成：{self._mux_output}")
        return {'FINISHED'}

    def cancel(self, context):
        if hasattr(self, '_mux_cancel'):
            self._mux_cancel.set()
            context.window_manager.event_timer_remove(self._mux_timer)

    def execute(self, context):
        settings = context.scene.htt_toolbox
        source_dir = bpy.path.abspath(settings.png_mov_source_dir).strip()
        if not source_dir or not os.path.isdir(source_dir):
            self.report({'WARNING'}, "请选择有效的 PNG 序列目录")
            return {'CANCELLED'}
        try:
            filenames = sequence_check.png_filenames(source_dir)
        except OSError as exc:
            self.report({'WARNING'}, f"无法读取 PNG 序列目录。{exc}")
            return {'CANCELLED'}
        if not filenames:
            self.report({'WARNING'}, "所选目录中没有 PNG 文件")
            return {'CANCELLED'}

        output_path = bpy.path.abspath(settings.png_mov_output_path).strip()
        if not output_path:
            self.report({'WARNING'}, "请选择 MOV 输出文件")
            return {'CANCELLED'}
        if not output_path.lower().endswith('.mov'):
            output_path += '.mov'
        output_dir = os.path.dirname(output_path)
        try:
            os.makedirs(output_dir, exist_ok=True)
        except OSError as exc:
            self.report({'ERROR'}, f"无法创建输出目录：{exc}")
            return {'CANCELLED'}
        if os.path.exists(output_path) and not settings.png_mov_overwrite:
            self.report({'WARNING'}, "MOV 输出文件已存在；请更换文件名或启用“允许覆盖已有文件”")
            return {'CANCELLED'}

        numbered = [(_png_frame_number(name), name) for name in filenames]
        missing_count = 0
        sequence_files = list(filenames)
        if all(number is not None for number, _name in numbered):
            missing_count = sum(max(0, numbered[index][0] - numbered[index - 1][0] - 1) for index in range(1, len(numbered)))
            if settings.png_mov_missing_mode == 'HOLD' and missing_count:
                if len(filenames) + missing_count > 100000:
                    self.report({'ERROR'}, "文件编号跨度过大，保持上一帧后会超过 100000 帧；请改用“跳过缺号”")
                    return {'CANCELLED'}
                sequence_files = [numbered[0][1]]
                for index in range(1, len(numbered)):
                    gap = numbered[index][0] - numbered[index - 1][0] - 1
                    if gap > 0:
                        sequence_files.extend([numbered[index - 1][1]] * gap)
                    sequence_files.append(numbered[index][1])

        if settings.png_mov_codec == 'PNG':
            if settings.png_mov_scale != '100':
                self.report({'WARNING'}, "原样无损转换不缩放；请把输出尺寸设为 100%")
                return {'CANCELLED'}
            if not bpy.app.background:
                from .mov_png import write_movie
                self._mux_settings = settings
                self._mux_count = len(sequence_files)
                self._mux_output = output_path
                self._mux_cancel = threading.Event()
                self._mux_progress = [0]
                self._mux_error = []
                fps, overwrite = settings.png_mov_fps, settings.png_mov_overwrite
                def copy_frames():
                    try:
                        write_movie(source_dir, sequence_files, output_path, fps, overwrite,
                                    self._mux_cancel, self._mux_progress)
                    except Exception as exc:
                        self._mux_error.append(str(exc))
                self._mux_thread = threading.Thread(target=copy_frames, daemon=True)
                self._mux_timer = context.window_manager.event_timer_add(0.1, window=context.window)
                context.window_manager.modal_handler_add(self)
                settings.png_mov_status = "正在原样无损封装；Esc 取消…"
                self._mux_thread.start()
                return {'RUNNING_MODAL'}
            try:
                from .mov_png import write_movie
                settings.png_mov_status = f"正在原样封装 {len(sequence_files)} 帧…"
                write_movie(source_dir, sequence_files, output_path,
                            settings.png_mov_fps, settings.png_mov_overwrite)
            except (OSError, ValueError, struct.error) as exc:
                settings.png_mov_status = "转换失败"
                self.report({'ERROR'}, f"PNG 无损封装失败：{exc}")
                return {'CANCELLED'}
            duration = len(sequence_files) / settings.png_mov_fps
            settings.png_mov_status = f"无损完成：{len(sequence_files)} 帧，{duration:.2f} 秒；原 PNG 数据未改变"
            self.report({'INFO'}, f"PNG 原样无损 MOV 已完成：{output_path}")
            return {'FINISHED'}

        first_path = os.path.join(source_dir, sequence_files[0])
        first_image = None
        try:
            first_image = bpy.data.images.load(first_path, check_existing=False)
            source_width, source_height = first_image.size[:]
        except RuntimeError as exc:
            self.report({'ERROR'}, f"无法读取第一张 PNG：{exc}")
            return {'CANCELLED'}
        finally:
            if first_image is not None:
                bpy.data.images.remove(first_image)
        scale = int(settings.png_mov_scale) / 100.0
        output_width = max(2, int(source_width * scale) // 2 * 2)
        output_height = max(2, int(source_height * scale) // 2 * 2)

        temp_scene = bpy.data.scenes.new("HTT_PNG序列转MOV_临时")
        known_images = {image.as_pointer() for image in bpy.data.images}
        try:
            # Compatibility encoders must not apply the scene's AgX again.
            temp_scene.view_settings.view_transform = 'Standard'
            temp_scene.view_settings.look = 'None'
            temp_scene.view_settings.exposure = 0.0
            temp_scene.view_settings.gamma = 1.0
            temp_scene.view_settings.use_curve_mapping = False
            editor = temp_scene.sequence_editor_create()
            sequences = editor.sequences if hasattr(editor, 'sequences') else editor.strips
            frame_end = len(sequence_files)
            background = sequences.new_effect(
                "透明区域背景",
                'COLOR',
                channel=1,
                frame_start=1,
                **({'length': frame_end} if bpy.app.version >= (5, 2, 0)
                   else {'frame_end': frame_end + 1}),
            )
            background.color = tuple(settings.png_mov_background)
            strip = sequences.new_image(
                "PNG序列",
                os.path.join(source_dir, sequence_files[0]),
                channel=2,
                frame_start=1,
            )
            for filename in sequence_files[1:]:
                strip.elements.append(filename)
            temp_scene.frame_start = 1
            temp_scene.frame_end = frame_end
            temp_scene.render.resolution_x = output_width
            temp_scene.render.resolution_y = output_height
            temp_scene.render.resolution_percentage = 100
            temp_scene.render.fps = settings.png_mov_fps
            temp_scene.render.fps_base = 1.0
            image_settings = temp_scene.render.image_settings
            if hasattr(image_settings, 'media_type'):
                image_settings.media_type = 'VIDEO'
            image_settings.file_format = 'FFMPEG'
            image_settings.color_mode = 'RGB'
            temp_scene.render.ffmpeg.format = 'QUICKTIME'
            temp_scene.render.ffmpeg.codec = settings.png_mov_codec
            temp_scene.render.ffmpeg.constant_rate_factor = settings.png_mov_quality
            temp_scene.render.ffmpeg.ffmpeg_preset = 'GOOD'
            temp_scene.render.ffmpeg.audio_codec = 'NONE'
            temp_scene.render.use_file_extension = False
            temp_scene.render.filepath = output_path
            settings.png_mov_status = f"正在转换 {frame_end} 帧…"
            with context.temp_override(scene=temp_scene):
                bpy.ops.render.render(animation=True)
        except (RuntimeError, OSError, TypeError) as exc:
            settings.png_mov_status = "转换失败"
            self.report({'ERROR'}, f"PNG 序列转 MOV 失败：{exc}")
            return {'CANCELLED'}
        finally:
            bpy.data.scenes.remove(temp_scene)
            for image in list(bpy.data.images):
                if image.as_pointer() not in known_images and image.users == 0:
                    bpy.data.images.remove(image)

        duration = len(sequence_files) / settings.png_mov_fps
        missing_text = f"；检测到 {missing_count} 个缺号" if missing_count else ""
        settings.png_mov_status = f"完成：{len(sequence_files)} 帧，{duration:.2f} 秒{missing_text}"
        self.report({'INFO'}, f"PNG 序列已转换为 MOV：{output_path}")
        if not bpy.app.background:
            def draw_popup(menu, _context):
                menu.layout.label(text=f"MOV 已完成：{len(sequence_files)} 帧 / {duration:.2f} 秒", icon='CHECKMARK')
                menu.layout.label(text=f"分辨率：{output_width} × {output_height}，{settings.png_mov_fps} FPS")
                if missing_count:
                    menu.layout.label(text=f"检测到 {missing_count} 个缺号，处理方式：{settings.png_mov_missing_mode}", icon='INFO')
                menu.layout.label(text="保存位置：")
                menu.layout.label(text=output_path, icon='FILE_FOLDER')

            context.window_manager.popup_menu(draw_popup, title="HTT PNG 转 MOV 完成", icon='CHECKMARK')
        return {'FINISHED'}


def _render_test_directory(settings):
    path = settings.render_output_dir.strip()
    if not path:
        raise ValueError("请选择输出目录")
    if path.startswith("//") and not bpy.data.is_saved:
        raise ValueError("工程尚未保存，请先保存工程或选择绝对输出路径")
    path = bpy.path.abspath(path)
    if not os.path.isabs(path):
        raise ValueError("请选择绝对路径或以 // 开头的工程相对路径")
    return os.path.normpath(path)


def _open_render_folder(directory):
    if not os.path.isdir(directory):
        raise ValueError("输出文件夹不存在，请检查路径或先渲染一次")
    if 'FINISHED' not in bpy.ops.wm.path_open(filepath=directory):
        raise RuntimeError("系统未能打开输出文件夹")


def _render_output_stamp(path):
    # A cancelled or skipped test may leave a previous render with the same name.
    try:
        info = os.stat(path)
        if info.st_size and os.path.isfile(path):
            return info.st_mtime_ns, info.st_size
    except OSError:
        pass
    return None


def _dlss5_module(suffix):
    direct = sys.modules.get(f"htt_dlss5.{suffix}")
    if direct is not None:
        return direct
    return next((module for name, module in sys.modules.items()
                 if name.endswith(f".htt_dlss5.{suffix}")), None)


class HTT_OT_open_render_folder(Operator):
    bl_idname = "htt_toolbox.open_render_folder"
    bl_label = "打开输出文件夹"
    bl_description = "打开渲染测试指定的文件夹，不创建目录、不打开文件、不触发渲染"

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        try:
            directory = _render_test_directory(settings)
            if '{' in directory or '}' in directory:
                # Only Blender knows which path templates this version supports.
                render = scene.render
                original = render.filepath
                try:
                    render.filepath = os.path.join(directory, "htt_test_")
                    frame = settings.render_test_frame if settings.render_test_mode == 'SINGLE' else settings.render_range_start
                    directory = os.path.dirname(render.frame_path(frame=frame))
                finally:
                    render.filepath = original
            _open_render_folder(directory)
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'WARNING'}, f"无法打开输出文件夹：{exc}")
            return {'CANCELLED'}
        return {'FINISHED'}


class HTT_OT_render_test(Operator):
    bl_idname = "htt_toolbox.render_test"
    bl_label = "开始渲染测试"
    bl_description = "按当前引擎与采样设置渲染指定单帧或范围；会写入所选目录，不修改模型，结束后恢复原输出设置"

    _timer = None
    _saved = None
    _result_path = ""

    @staticmethod
    def _dlss5_pending():
        """DLSS5 在图形界面用定时器异步覆盖 PNG，必须等它结束再恢复路径。"""
        dlss_render = _dlss5_module("render")
        dlss_pipeline = _dlss5_module("pipeline")
        if dlss_render is None:
            return False
        queue_pending = bool(
            getattr(dlss_render, "_frame_queue", None)
            or getattr(dlss_render, "_queue_registered", False)
        )
        pipeline_pending = bool(
            dlss_pipeline is not None
            and callable(getattr(dlss_pipeline, "busy", None))
            and dlss_pipeline.busy()
        )
        return queue_pending or pipeline_pending

    def _restore(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if self._saved is None:
            return
        saved = self._saved
        self._saved = None
        # While DLSS runs the user may switch scenes or remove the original.
        scene = saved["scene"]
        try:
            render = scene.render
        except ReferenceError:
            return
        image = render.image_settings
        render.filepath = saved["filepath"]
        render.use_file_extension = saved["use_file_extension"]
        render.use_compositing = saved["use_compositing"]
        try:
            if saved['media_type'] is not None:
                image.media_type = saved['media_type']
            image.file_format = saved["file_format"]
            # RGBA availability depends on the active video codec.
            render.ffmpeg.format = saved["ffmpeg_format"]
            render.ffmpeg.codec = saved["ffmpeg_codec"]
            image.color_mode = saved["color_mode"]
            image.color_depth = saved["color_depth"]
        finally:
            scene.frame_start = saved["frame_start"]
            scene.frame_end = saved["frame_end"]
            scene.frame_set(saved["frame_current"], subframe=saved["frame_subframe"])
        return scene

    def _complete(self, context):
        scene = self._restore(context)
        if scene is None:
            self.report({'WARNING'}, "原渲染场景已删除，已结束测试")
            return {'CANCELLED'}
        settings = scene.htt_toolbox
        result_path = self._result_path
        settings.render_test_status = "渲染及后处理完成"
        self.report({'INFO'}, f"渲染测试完成：{result_path}")
        if not bpy.app.background:
            if self._auto_open_path:
                try:
                    stamp = _render_output_stamp(self._auto_open_path)
                    if not stamp or stamp == self._auto_open_before:
                        raise ValueError("未检测到本次新输出")
                    if self._dlss5_expected:
                        pipeline = _dlss5_module('pipeline')
                        if getattr(pipeline, '_last', self._dlss5_expected) != self._dlss5_expected:
                            raise ValueError("DLSS5 未确认末帧增强成功，请检查后处理状态")
                    _open_render_folder(os.path.dirname(self._auto_open_path))
                except Exception as exc:
                    self.report({'WARNING'}, f"渲染已完成，未打开输出文件夹：{exc}")
            mode = settings.render_test_mode
            if mode == 'SINGLE':
                summary = f"单帧 PNG 已完成：第 {settings.render_test_frame} 帧"
                location = result_path
            elif settings.render_range_format == 'PNG':
                summary = f"PNG 序列已完成：{settings.render_range_start}-{settings.render_range_end} 帧"
                location = result_path
            else:
                summary = f"MOV 视频已完成：{settings.render_range_start}-{settings.render_range_end} 帧"
                location = result_path

            def draw_popup(menu, _context):
                menu.layout.label(text=summary, icon='CHECKMARK')
                menu.layout.label(text="渲染及后处理均已完成。", icon='INFO')
                menu.layout.label(text="保存位置：")
                menu.layout.label(text=location, icon='FILE_FOLDER')

            context.window_manager.popup_menu(draw_popup, title="HTT 渲染完成", icon='CHECKMARK')
        return {'FINISHED'}

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        try:
            output_dir = _render_test_directory(settings)
        except (ValueError, OSError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        if settings.render_test_mode == 'RANGE' and settings.render_range_end < settings.render_range_start:
            self.report({'WARNING'}, "结束帧不能小于起始帧")
            return {'CANCELLED'}
        if settings.render_test_mode == 'RANGE' and settings.render_range_format == 'MOV':
            dlss_node = _dlss5_module('node')
            if dlss_node is not None and dlss_node.active_node(scene) is not None:
                settings.render_test_status = "DLSS5 请先输出 PNG 序列，再转 MOV"
                self.report({'WARNING'}, "DLSS5 不支持直接增强 MOV：请选择 PNG 序列，完成后使用“PNG 序列转 MOV”")
                return {'CANCELLED'}
        render = scene.render
        image = render.image_settings
        saved = {
            "scene": scene,
            "filepath": render.filepath,
            "use_file_extension": render.use_file_extension,
            "use_compositing": render.use_compositing,
            "file_format": image.file_format,
            "media_type": getattr(image, 'media_type', None),
            "color_mode": image.color_mode,
            "color_depth": image.color_depth,
            "frame_start": scene.frame_start,
            "frame_end": scene.frame_end,
            "frame_current": scene.frame_current,
            "frame_subframe": scene.frame_subframe,
            "ffmpeg_format": render.ffmpeg.format,
            "ffmpeg_codec": render.ffmpeg.codec,
        }
        self._saved = saved
        settings.render_test_status = "正在渲染…"

        try:
            # Render output uses Composite / active Group Output, not Viewer.
            # Enable compositing only for this test; preserve the user's setting.
            render.use_compositing = True
            if hasattr(image, 'media_type'):
                image.media_type = 'IMAGE'
            if settings.render_test_mode == 'SINGLE':
                frame = settings.render_test_frame
                scene.frame_set(frame)
                image.file_format = 'PNG'
                image.color_mode = 'RGBA' if render.film_transparent else 'RGB'
                image.color_depth = '8'
                render.use_file_extension = True
                # A one-frame sequence uses the same frame_path() as DLSS5's
                # render_write handler. write_still with an explicit filename
                # instead produces a different handler path (extra frame suffix).
                scene.frame_start = scene.frame_end = frame
                render.filepath = os.path.join(output_dir, "htt_test_")
            else:
                scene.frame_start = settings.render_range_start
                scene.frame_end = settings.render_range_end
                if settings.render_range_format == 'PNG':
                    image.file_format = 'PNG'
                    image.color_mode = 'RGBA' if render.film_transparent else 'RGB'
                    image.color_depth = '8'
                    render.use_file_extension = True
                    render.filepath = os.path.join(output_dir, "htt_test_")
                else:
                    if hasattr(image, 'media_type'):
                        image.media_type = 'VIDEO'
                    image.file_format = 'FFMPEG'
                    render.ffmpeg.format = 'QUICKTIME'
                    render.ffmpeg.codec = 'H264'
                    render.use_file_extension = False
                    render.filepath = os.path.join(output_dir, "htt_test.mov")
            # frame_path resolves Blender's path templates before creating/opening a directory.
            first_output = render.frame_path(frame=scene.frame_start)
            directory = os.path.dirname(first_output)
            os.makedirs(directory, exist_ok=True)
            sequence = settings.render_test_mode == 'RANGE' and settings.render_range_format == 'PNG'
            result_path = directory if sequence else first_output
            self._auto_open_path = None
            self._dlss5_expected = None
            if settings.render_auto_open_folder and not bpy.app.background:
                last_frame = scene.frame_end - (scene.frame_end - scene.frame_start) % scene.frame_step
                self._auto_open_path = render.frame_path(frame=last_frame) if sequence else first_output
                self._auto_open_before = _render_output_stamp(self._auto_open_path)
            if 'FINISHED' not in bpy.ops.render.render(animation=True):
                self.cancel(context)
                return {'CANCELLED'}
            self._result_path = result_path
            if not bpy.app.background and self._dlss5_pending():
                if self._auto_open_path:
                    self._dlss5_expected = (scene.name, last_frame)
                settings.render_test_status = "渲染完成，正在等待 DLSS5 后处理…"
                self._timer = context.window_manager.event_timer_add(0.1, window=context.window)
                context.window_manager.modal_handler_add(self)
                return {'RUNNING_MODAL'}
        except Exception as exc:
            return self._failed(context, exc)
        return self._complete(context)

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        try:
            if self._dlss5_pending():
                return {'RUNNING_MODAL'}
        except Exception as exc:
            return self._failed(context, exc)
        return self._complete(context)

    def _failed(self, context, exc):
        scene = self._restore(context)
        if scene is not None:
            scene.htt_toolbox.render_test_status = "渲染失败"
        self.report({'ERROR'}, f"渲染测试失败：{exc}")
        return {'CANCELLED'}

    def cancel(self, context):
        scene = self._restore(context)
        if scene is not None:
            scene.htt_toolbox.render_test_status = "渲染已取消"


class HTT_OT_check_shadow_range(Operator):
    bl_idname = "htt_toolbox.check_shadow_range"
    bl_label = "检查最终渲染阴影"
    bl_description = "抽样渲染最终画面；临时EXR用于读取像素，结束后自动清理，恢复帧与分辨率；Esc可在帧间取消"

    _timer = None

    def _prepare(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        if settings.shadow_check_end < settings.shadow_check_start:
            self.report({'WARNING'}, "结束帧不能小于起始帧")
            return False
        if scene.camera is None:
            self.report({'WARNING'}, "场景没有活动相机，无法检查最终画面")
            return False
        profiles = {
            'QUICK': (25, 10, 60),
            'STANDARD': (50, 3, 120),
            'FINAL': (scene.render.resolution_percentage, 1, 240),
        }
        percent, base_step, maximum = profiles[settings.shadow_check_quality]
        count = settings.shadow_check_end - settings.shadow_check_start + 1
        self._step = max(base_step, math.ceil(count / maximum))
        self._frames = list(range(settings.shadow_check_start, settings.shadow_check_end + 1, self._step))
        if self._frames[-1] != settings.shadow_check_end:
            self._frames.append(settings.shadow_check_end)
        self._index = 0
        self._previous = None
        self._transitions = []
        self._scene = scene
        self._original_frame = scene.frame_current
        self._original_subframe = scene.frame_subframe
        self._original_percent = scene.render.resolution_percentage
        self._used_percent = percent
        self._engine = scene.render.engine
        self._pool_size = None
        self._shadow_scale = None
        if self._engine == _eevee_engine():
            self._pool_size = int(scene.eevee.shadow_pool_size)
            self._shadow_scale = scene.eevee.shadow_resolution_scale
        self._temp_dir = tempfile.TemporaryDirectory(prefix='htt_shadow_')
        scene.render.resolution_percentage = percent
        settings.shadow_check_status = f"准备检查 {len(self._frames)} 帧…"
        settings.shadow_check_report = ""
        return True

    def _read_luminance(self, context):
        # Render Result is a multilayer render buffer: its Python pixels may be
        # empty even after a successful render. A temporary linear EXR provides
        # a readable image without changing the user's compositor.
        image = bpy.data.images.get("Render Result")
        if image is None:
            raise RuntimeError("没有取得 Render Result")
        output = context.scene.render.image_settings
        original = (output.file_format, output.color_mode, output.color_depth)
        original_media = getattr(output, 'media_type', None)
        ffmpeg = context.scene.render.ffmpeg
        original_video = (ffmpeg.format, ffmpeg.codec)
        path = os.path.join(self._temp_dir.name, 'sample.exr')
        loaded = None
        try:
            if original_media is not None:
                output.media_type = 'IMAGE'
            output.file_format = 'OPEN_EXR'
            output.color_mode = 'RGBA'
            output.color_depth = '32'
            image.save_render(path, scene=context.scene)
            loaded = bpy.data.images.load(path, check_existing=False)
            total = len(loaded.pixels)
            if total < 4:
                raise RuntimeError('渲染结果没有可读取的像素')
            pixels = array('f', [0.0]) * total
            loaded.pixels.foreach_get(pixels)
            stride = max(1, math.ceil((total // 4) / 20000))
            return [0.2126 * pixels[i] + 0.7152 * pixels[i + 1] + 0.0722 * pixels[i + 2]
                    for i in range(0, total, stride * 4)]
        finally:
            if loaded is not None:
                bpy.data.images.remove(loaded)
            if original_media is not None:
                output.media_type = original_media
            output.file_format = original[0]
            if original[0] == 'FFMPEG':
                # Blender 4.2 resets the container and codec on re-entering video mode.
                ffmpeg.format, ffmpeg.codec = original_video
            output.color_mode, output.color_depth = original[1:]

    def _process_next(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        frame = self._frames[self._index]
        scene.frame_set(frame)
        settings.shadow_check_status = f"正在渲染 {frame} 帧（{self._index + 1}/{len(self._frames)}）"
        if 'FINISHED' not in bpy.ops.render.render(write_still=False):
            raise RuntimeError("渲染已取消，没有读取之前的渲染结果")
        current = self._read_luminance(context)
        if self._previous is not None and len(current) == len(self._previous):
            differences = [abs(a - b) for a, b in zip(current, self._previous)]
            mean_difference = sum(differences) / len(differences)
            dark_changed = sum(
                1 for a, b, difference in zip(current, self._previous, differences)
                if difference > 0.12 and min(a, b) < 0.55
            ) / len(differences)
            self._transitions.append((frame, mean_difference, dark_changed))
        self._previous = current
        self._index += 1

    def _restore(self, context):
        try:
            self._scene.render.resolution_percentage = self._original_percent
            self._scene.frame_set(self._original_frame, subframe=self._original_subframe)
        except ReferenceError:
            pass  # The original scene was deleted between samples.
        if getattr(self, '_temp_dir', None) is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

    def _finish_report(self, context, cancelled=False):
        settings = self._scene.htt_toolbox
        scores = [mean + dark * 0.5 for _frame, mean, dark in self._transitions]
        median_score = statistics.median(scores) if scores else 0.0
        deviations = [abs(score - median_score) for score in scores]
        mad = statistics.median(deviations) if deviations else 0.0
        threshold = median_score + max(settings.shadow_flicker_sensitivity, mad * 4.0)
        suspicious = [
            frame for (frame, mean, dark), score in zip(self._transitions, scores)
            if score > threshold and dark > 0.01
        ]
        lines = [
            f"HTT 最终画面检查：{settings.shadow_check_start}-{settings.shadow_check_end}，"
            f"实际步长 {self._step}，渲染 {self._index}/{len(self._frames)} 帧，分辨率 {self._used_percent}%"
        ]
        if cancelled:
            lines.append("[警告] 检查已取消，以下结果只覆盖已完成的采样帧。")
            lines.append("[处理] 缩短帧范围或选择快速档后重新检查。")
        if self._engine == _eevee_engine():
            lights = sum(1 for obj in self._scene.objects if obj.type == 'LIGHT' and not obj.hide_render)
            lines.append(f"[通过] Eevee 阴影池 {self._pool_size} MB；阴影分辨率比例 {self._shadow_scale:.2f}；可渲染灯光 {lights} 个。")
            if self._pool_size <= 512 and (lights >= 4 or self._shadow_scale > 1.0):
                lines.append("[警告] 当前阴影池配置存在容量压力，复杂镜头可能出现阴影缺块或闪烁。")
                lines.append("[处理] 在“渲染属性 → 性能 → 阴影”增大 Shadow Pool Size；512 MB 可先试 1024 MB，再用最终档复查。")
        else:
            lines.append("[警告] 当前不是 Eevee Next，无法判断 Eevee Shadow Pool 风险。")
            lines.append("[处理] 若最终使用 Eevee，请切换到 Eevee 后再检查；Cycles 没有同一套 Shadow Pool。")
        if suspicious:
            lines.append(f"[警告] 疑似整幅画面阴影/暗部突变帧：{_frame_ranges(suspicious)}")
            lines.append("[处理] 分别渲染异常帧及其前一帧对比；优先增大阴影池，再检查灯光、相机、材质和降噪动画。")
        elif len(scores) < 3:
            lines.append("[警告] 有效帧间对比不足 3 组，无法可靠判断暗部跳变。")
            lines.append("[处理] 扩大帧范围或提高检查质量，至少采样 4 帧。")
        else:
            lines.append("[通过] 已采样画面未发现明显的异常暗部跳变。")
            lines.append("[处理] 抽样不能证明所有帧正常；交付前用最终档检查完整关键范围。")
        settings.shadow_check_report = "\n".join(lines)
        settings.shadow_check_status = "已取消" if cancelled else "检查完成"
        print("\n" + settings.shadow_check_report + "\n")

    def execute(self, context):
        if not self._prepare(context):
            return {'CANCELLED'}
        try:
            while self._index < len(self._frames):
                self._process_next(context)
            self._finish_report(context)
        except Exception as exc:
            self._scene.htt_toolbox.shadow_check_status = "检查失败"
            self.report({'ERROR'}, f"检查失败：{exc}")
            return {'CANCELLED'}
        finally:
            self._restore(context)
        return {'FINISHED'}

    def invoke(self, context, _event):
        if bpy.app.background:
            return self.execute(context)
        if not self._prepare(context):
            return {'CANCELLED'}
        self._timer = context.window_manager.event_timer_add(0.1, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if context.scene != self._scene:
            self.cancel(context)
            self.report({'WARNING'}, "已切换场景，阴影检查已取消")
            return {'CANCELLED'}
        if event.type == 'ESC':
            self._finish_report(context, cancelled=True)
            self._restore(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        try:
            self._process_next(context)
        except Exception as exc:
            self._scene.htt_toolbox.shadow_check_status = "检查失败"
            self.report({'ERROR'}, f"检查失败：{exc}")
            self._restore(context)
            return {'CANCELLED'}
        if self._index >= len(self._frames):
            self._finish_report(context)
            self._restore(context)
            return {'FINISHED'}
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        try:
            self._scene.htt_toolbox.shadow_check_status = "已取消"
        except ReferenceError:
            pass
        self._restore(context)


class HTT_OT_check_shadow_fast(Operator):
    bl_idname = "htt_toolbox.check_shadow_fast"
    bl_label = "无渲染快速检查"
    bl_description = "只推进时间轴，不渲染图片；快速检查阴影池配置以及灯光投影、能量、可见性和变换跳变，完成后恢复原帧"

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        if settings.shadow_check_end < settings.shadow_check_start:
            self.report({'WARNING'}, "结束帧不能小于起始帧")
            return {'CANCELLED'}
        profiles = {
            'QUICK': (10, 60),
            'STANDARD': (3, 200),
            'FINAL': (1, 500),
        }
        base_step, maximum = profiles[settings.shadow_check_quality]
        count = settings.shadow_check_end - settings.shadow_check_start + 1
        step = max(base_step, math.ceil(count / maximum))
        frames = list(range(settings.shadow_check_start, settings.shadow_check_end + 1, step))
        if frames[-1] != settings.shadow_check_end:
            frames.append(settings.shadow_check_end)

        issues = {
            "投影灯光数量变化": [],
            "灯光开启或关闭投影": [],
            "灯光能量突然变化": [],
            "灯光位置或角度突然变化": [],
        }
        original_frame = scene.frame_current
        original_subframe = scene.frame_subframe
        previous = None
        settings.shadow_check_status = f"正在无渲染检查 {len(frames)} 帧…"
        try:
            for frame in frames:
                scene.frame_set(frame)
                context.view_layer.update()
                current = {}
                for obj in scene.objects:
                    if obj.type != 'LIGHT':
                        continue
                    current[obj.name] = {
                        "active": not obj.hide_render and obj.data.use_shadow and obj.data.energy > 0.0,
                        "use_shadow": obj.data.use_shadow,
                        "energy": obj.data.energy,
                        "location": obj.matrix_world.translation.copy(),
                        "rotation": obj.matrix_world.to_quaternion(),
                    }
                if previous is not None:
                    active_now = sum(item["active"] for item in current.values())
                    active_before = sum(item["active"] for item in previous.values())
                    if active_now != active_before:
                        issues["投影灯光数量变化"].append(frame)
                    for name in current.keys() & previous.keys():
                        now = current[name]
                        before = previous[name]
                        if now["use_shadow"] != before["use_shadow"]:
                            issues["灯光开启或关闭投影"].append(frame)
                        denominator = max(abs(before["energy"]), 1.0)
                        if abs(now["energy"] - before["energy"]) / denominator > 0.5:
                            issues["灯光能量突然变化"].append(frame)
                        position_jump = (now["location"] - before["location"]).length
                        angle_jump = now["rotation"].rotation_difference(before["rotation"]).angle
                        if position_jump > 10.0 or angle_jump > math.radians(45.0):
                            issues["灯光位置或角度突然变化"].append(frame)
                previous = current
        finally:
            scene.frame_set(original_frame, subframe=original_subframe)

        lines = [
            f"HTT 无渲染检查：{settings.shadow_check_start}-{settings.shadow_check_end}，"
            f"实际步长 {step}，采样 {len(frames)} 帧"
        ]
        if scene.render.engine == _eevee_engine():
            pool = int(scene.eevee.shadow_pool_size)
            scale = scene.eevee.shadow_resolution_scale
            lights = sum(1 for obj in scene.objects if obj.type == 'LIGHT' and not obj.hide_render and obj.data.use_shadow)
            lines.append(f"[通过] Eevee 阴影池 {pool} MB；阴影分辨率比例 {scale:.2f}；投影灯光 {lights} 个。")
            if pool <= 512 and (lights >= 4 or scale > 1.0):
                lines.append("[警告] 当前配置存在阴影池容量压力。")
                lines.append("[处理] 优先使用“阴影池提升一级”，然后重新快速检查。")
        else:
            lines.append("[警告] 当前不是 Eevee Next，无法判断 Eevee Shadow Pool 风险。")
            lines.append("[处理] 如果最终使用 Eevee，请切换渲染引擎后重新检查。")

        advice = {
            "投影灯光数量变化": "检查灯光的渲染可见性、能量关键帧以及驱动器。",
            "灯光开启或关闭投影": "检查灯光 Use Shadow 的关键帧，避免非预期切换。",
            "灯光能量突然变化": "检查灯光 Energy 曲线，必要时改用平滑插值。",
            "灯光位置或角度突然变化": "检查灯光位置、旋转、父级和约束切换；镜头切换时可忽略预期跳变。",
        }
        active = False
        for name, issue_frames in issues.items():
            if not issue_frames:
                continue
            active = True
            lines.append(f"[警告] {name}：{_frame_ranges(issue_frames)}")
            lines.append(f"[处理] {advice[name]}")
        if not active:
            lines.append("[通过] 未发现灯光设置或变换的明显跳变。")
        lines.append("[处理] 本检查没有渲染像素，不能确认材质暗部闪烁或实际阴影缺块；交付前仍建议对风险范围使用最终渲染确认。")
        settings.shadow_check_report = "\n".join(lines)
        settings.shadow_check_status = "无渲染快速检查完成"
        print("\n" + settings.shadow_check_report + "\n")
        self.report({'INFO'}, f"无渲染检查完成，共采样 {len(frames)} 帧")
        return {'FINISHED'}


def _capture_shadow_fix_backup(scene):
    key = scene.as_pointer()
    if key not in _SHADOW_FIX_BACKUP:
        _SHADOW_FIX_BACKUP[key] = {
            "pool": scene.eevee.shadow_pool_size,
            "scale": scene.eevee.shadow_resolution_scale,
            "volumetric": scene.eevee.use_volumetric_shadows,
            "lights": {
                obj.name: (obj.data.use_shadow, getattr(obj.data, "use_shadow_jitter", False))
                for obj in scene.objects if obj.type == 'LIGHT'
            },
        }


class HTT_OT_apply_shadow_fix(Operator):
    bl_idname = "htt_toolbox.apply_shadow_fix"
    bl_label = "应用阴影修复"
    bl_description = "保存当前阴影设置后应用所选修复；不会修改模型，可用“恢复修改前设置”撤回"
    bl_options = {'REGISTER', 'UNDO'}

    action: EnumProperty(
        items=(
            ('POOL', "提升阴影池", "把 Shadow Pool Size 提升一级，优先推荐"),
            ('RESOLUTION', "降低阴影分辨率", "应用界面选择的全局阴影分辨率比例"),
            ('VOLUMETRIC', "关闭体积阴影", "关闭 Eevee 体积阴影，可能改变雾和体积光效果"),
            ('LIGHT_SHADOW', "关闭所选灯光投影", "关闭活动灯光的阴影，可能明显改变画面"),
            ('LIGHT_JITTER', "关闭所选灯光抖动", "关闭活动灯光 Shadow Jitter，可能改变柔和阴影"),
        ),
        options={'HIDDEN'},
    )

    def invoke(self, context, event):
        if self.action in {'VOLUMETRIC', 'LIGHT_SHADOW', 'LIGHT_JITTER'}:
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        if scene.render.engine != _eevee_engine():
            self.report({'WARNING'}, "这些修复仅适用于 Eevee Next")
            return {'CANCELLED'}
        if self.action == 'POOL':
            sizes = scene.eevee.bl_rna.properties['shadow_pool_size'].enum_items.keys()
            current = scene.eevee.shadow_pool_size
            target = min((int(size) for size in sizes if size.isdigit() and int(size) > int(current)), default=None)
            if target is None:
                self.report({'INFO'}, f"阴影池已经是最大值 {current} MB")
                return {'CANCELLED'}
            _capture_shadow_fix_backup(scene)
            scene.eevee.shadow_pool_size = str(target)
            message = f"阴影池已从 {current} MB 提升到 {target} MB"
        elif self.action == 'RESOLUTION':
            old = scene.eevee.shadow_resolution_scale
            target = float(settings.shadow_resolution_target)
            _capture_shadow_fix_backup(scene)
            scene.eevee.shadow_resolution_scale = target
            message = f"全局阴影分辨率已从 {old:.0%} 调整为 {target:.0%}"
        elif self.action == 'VOLUMETRIC':
            _capture_shadow_fix_backup(scene)
            scene.eevee.use_volumetric_shadows = False
            message = "已关闭体积阴影；请检查雾和体积光效果"
        else:
            obj = context.active_object
            if obj is None or obj.type != 'LIGHT':
                self.report({'WARNING'}, "请先在物体模式选择一盏次要灯光")
                return {'CANCELLED'}
            if self.action == 'LIGHT_SHADOW':
                _capture_shadow_fix_backup(scene)
                obj.data.use_shadow = False
                message = f"已关闭灯光“{obj.name}”的投影"
            else:
                if not hasattr(obj.data, "use_shadow_jitter"):
                    self.report({'WARNING'}, "所选灯光不支持 Shadow Jitter")
                    return {'CANCELLED'}
                _capture_shadow_fix_backup(scene)
                obj.data.use_shadow_jitter = False
                message = f"已关闭灯光“{obj.name}”的 Shadow Jitter"

        settings.shadow_check_status = message + "；建议重新检查"
        self.report({'INFO'}, message)
        return {'FINISHED'}


class HTT_OT_restore_shadow_fixes(Operator):
    bl_idname = "htt_toolbox.restore_shadow_fixes"
    bl_label = "恢复修改前设置"
    bl_description = "恢复本次修复前保存的阴影池、分辨率、体积阴影及各灯光阴影设置；不会修改模型"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene.as_pointer() in _SHADOW_FIX_BACKUP

    def execute(self, context):
        scene = context.scene
        backup = _SHADOW_FIX_BACKUP.pop(scene.as_pointer(), None)
        if backup is None:
            self.report({'WARNING'}, "没有可恢复的阴影设置快照")
            return {'CANCELLED'}
        scene.eevee.shadow_pool_size = backup["pool"]
        scene.eevee.shadow_resolution_scale = backup["scale"]
        scene.eevee.use_volumetric_shadows = backup["volumetric"]
        for name, (use_shadow, use_jitter) in backup["lights"].items():
            obj = scene.objects.get(name)
            if obj is None or obj.type != 'LIGHT':
                continue
            obj.data.use_shadow = use_shadow
            if hasattr(obj.data, "use_shadow_jitter"):
                obj.data.use_shadow_jitter = use_jitter
        scene.htt_toolbox.shadow_check_status = "已恢复修改前的阴影设置"
        self.report({'INFO'}, "已恢复修改前的阴影设置")
        return {'FINISHED'}


def _animation_data_has_content(owner):
    animation_data = getattr(owner, "animation_data", None)
    if animation_data is None:
        return False
    return bool(animation_data.action or animation_data.drivers or any(track.strips for track in animation_data.nla_tracks))


def _object_animation_reasons(obj):
    reasons = []
    animation_data = getattr(obj, "animation_data", None)
    if animation_data and animation_data.action:
        reasons.append("对象关键帧")
    if animation_data and animation_data.nla_tracks:
        reasons.append("NLA")
    if animation_data and animation_data.drivers:
        reasons.append("驱动")
    if any(not ground.is_offset(con) for con in obj.constraints) or (
            obj.type == 'ARMATURE' and any(bone.constraints for bone in obj.pose.bones)):
        reasons.append("约束")
    if ground._MOTION in obj:
        reasons.append("防穿地修正")
    if _animation_data_has_content(getattr(obj, "data", None)):
        reasons.append("对象数据")
    shape_keys = getattr(getattr(obj, "data", None), "shape_keys", None)
    if _animation_data_has_content(shape_keys):
        reasons.append("形态键")
    materials = {
        slot.material for slot in getattr(obj, "material_slots", ())
        if slot.material is not None and _animation_data_has_content(slot.material)
    }
    if materials:
        reasons.append("材质动画")
    return reasons


def _object_animation_owners(obj):
    """Animation owners associated with one object, without duplicates."""
    owners = [obj, getattr(obj, "data", None)]
    if ground._MOTION in obj:
        owners.append(obj[ground._MOTION].get("ctrl"))
    owners.append(getattr(getattr(obj, "data", None), "shape_keys", None))
    owners.extend(
        slot.material for slot in getattr(obj, "material_slots", ())
        if slot.material is not None
    )
    unique = []
    seen = set()
    for owner in owners:
        if owner is None:
            continue
        pointer = owner.as_pointer()
        if pointer not in seen:
            seen.add(pointer)
            unique.append(owner)
    return unique


def _action_fcurves(action):
    """Return legacy and layered Action F-curves on Blender 4.2-5.2."""
    curves = []
    try:
        curves.extend(action.fcurves)
    except (AttributeError, RuntimeError):
        pass
    if curves:
        return curves
    for layer in getattr(action, "layers", ()):  # Blender 4.4+ layered Actions
        for strip in getattr(layer, "strips", ()):
            for channelbag in getattr(strip, "channelbags", ()):
                curves.extend(getattr(channelbag, "fcurves", ()))
    return curves


def _scale_action_time(action, anchor, ratio):
    for fcurve in _action_fcurves(action):
        for point in fcurve.keyframe_points:
            point.co.x = anchor + (point.co.x - anchor) * ratio
            point.handle_left.x = anchor + (point.handle_left.x - anchor) * ratio
            point.handle_right.x = anchor + (point.handle_right.x - anchor) * ratio
        for point in getattr(fcurve, "sampled_points", ()):
            point.co.x = anchor + (point.co.x - anchor) * ratio
        fcurve.update()


def _copy_shared_action(owner):
    animation_data = getattr(owner, "animation_data", None)
    if animation_data is None or animation_data.action is None:
        return None
    action = animation_data.action
    if action.users > 1:
        action = action.copy()
        action.name = f"{action.name}_HTT帧率转换"
        animation_data.action = action
    return action


def _scale_owner_action(owner, anchor, ratio, handled_actions):
    action = _copy_shared_action(owner)
    if action is None or action.as_pointer() in handled_actions:
        return 0
    _scale_action_time(action, anchor, ratio)
    handled_actions.add(action.as_pointer())
    return 1


def _scale_nla_strips(animation_data, anchor, ratio):
    count = 0
    if animation_data is None:
        return count
    for track in animation_data.nla_tracks:
        for strip in track.strips:
            original_start = strip.frame_start
            strip.frame_start = anchor + (original_start - anchor) * ratio
            strip.scale *= ratio
            count += 1
    return count


class HTT_UL_animation_targets(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row(align=True)
            row.prop(item, "enabled", text="")
            row.label(text=item.object_name, icon='OBJECT_DATA')
            row.prop(item, "bake_first", text="烘焙")
        else:
            layout.label(text=item.object_name)


class HTT_OT_scan_animation_targets(Operator):
    bl_idname = "htt_toolbox.scan_animation_targets"
    bl_label = "扫描需要补帧的对象"
    bl_description = "只读扫描有关键帧、NLA、驱动、约束、对象数据或形态键动画的对象；不会修改动画"

    def execute(self, context):
        settings = context.scene.htt_toolbox
        settings.animation_targets.clear()
        bake_recommended = 0
        for obj in sorted(context.scene.objects, key=lambda value: value.name.lower()):
            if ground._TAG in obj:
                continue
            reasons = _object_animation_reasons(obj)
            if not reasons:
                continue
            item = settings.animation_targets.add()
            item.object_name = obj.name
            item.object_type = obj.type
            item.reason = "、".join(reasons)
            item.enabled = True
            # Baking a world offset with clear_constraints=False would apply it twice.
            has_offset = any(ground.is_offset(con) for con in obj.constraints)
            item.bake_first = not has_offset and any(reason in reasons for reason in ("驱动", "约束"))
            bake_recommended += int(item.bake_first)
        settings.animation_status = f"找到 {len(settings.animation_targets)} 个对象；其中 {bake_recommended} 个建议先烘焙"
        self.report({'INFO'}, settings.animation_status)
        return {'FINISHED'}


class HTT_OT_select_animation_targets(Operator):
    bl_idname = "htt_toolbox.select_animation_targets"
    bl_label = "设置补帧对象"
    bl_description = "批量勾选或取消扫描列表中的对象；不会修改动画"

    enabled: BoolProperty(default=True)

    def execute(self, context):
        for item in context.scene.htt_toolbox.animation_targets:
            item.enabled = self.enabled
        return {'FINISHED'}


class HTT_OT_convert_animation_fps(Operator):
    bl_idname = "htt_toolbox.convert_animation_fps"
    bl_label = "转换勾选对象（时长不变）"
    bl_description = "按目标/原帧率比例放大勾选对象的动画时间；勾选“烘焙”的对象会先逐帧记录可视变换。此操作会修改关键帧，请先保存工程副本"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        scene = context.scene
        settings = scene.htt_toolbox
        targets = [item for item in settings.animation_targets if item.enabled and scene.objects.get(item.object_name)]
        if not targets:
            self.report({'WARNING'}, "请先扫描并至少勾选一个对象")
            return {'CANCELLED'}
        if any(item.bake_first and any(ground.is_offset(c) for c in scene.objects[item.object_name].constraints)
               for item in targets):
            self.report({'WARNING'}, "贴地修正会被重复烘焙，请先恢复贴地或取消该对象的“先烘焙”")
            return {'CANCELLED'}
        source_fps = settings.animation_source_fps
        target_fps = settings.animation_target_fps
        if source_fps == target_fps:
            self.report({'WARNING'}, "原帧率和目标帧率相同，无需转换")
            return {'CANCELLED'}
        conversion_key = "htt_toolbox_fps_conversion"
        previous = scene.get(conversion_key)
        if previous and tuple(previous[:2]) == (source_fps, target_fps):
            self.report({'WARNING'}, "本场景已经执行过相同的帧率转换；如需重做，请先撤销或打开转换前的工程副本")
            return {'CANCELLED'}
        ratio = target_fps / source_fps
        anchor = scene.frame_start
        original_end = scene.frame_end
        original_frame = scene.frame_current
        original_active = context.view_layer.objects.active
        original_selected = [obj for obj in context.selected_objects]
        baked = 0
        actions = 0
        nla_strips = 0
        driver_warnings = 0
        try:
            if context.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            for item in targets:
                obj = scene.objects.get(item.object_name)
                if not item.bake_first:
                    continue
                bpy.ops.object.select_all(action='DESELECT')
                obj.select_set(True)
                context.view_layer.objects.active = obj
                channel_types = {'OBJECT', 'POSE'} if obj.type == 'ARMATURE' else {'OBJECT'}
                result = bpy.ops.nla.bake(
                    frame_start=scene.frame_start,
                    frame_end=scene.frame_end,
                    step=1,
                    only_selected=True,
                    visual_keying=True,
                    clear_constraints=False,
                    clear_parents=False,
                    use_current_action=True,
                    clean_curves=False,
                    bake_types=channel_types,
                )
                if 'FINISHED' in result:
                    baked += 1

            handled_actions = set()
            handled_owners = set()
            for item in targets:
                obj = scene.objects.get(item.object_name)
                for owner in _object_animation_owners(obj):
                    owner_pointer = owner.as_pointer()
                    if owner_pointer in handled_owners:
                        continue
                    handled_owners.add(owner_pointer)
                    actions += _scale_owner_action(owner, anchor, ratio, handled_actions)
                    animation_data = getattr(owner, "animation_data", None)
                    nla_strips += _scale_nla_strips(animation_data, anchor, ratio)
                    if getattr(animation_data, "drivers", None):
                        driver_warnings += 1

            if settings.animation_scale_scene:
                scene.frame_end = anchor + round((original_end - anchor + 1) * ratio) - 1
                if scene.use_preview_range:
                    scene.frame_preview_start = anchor + round((scene.frame_preview_start - anchor) * ratio)
                    scene.frame_preview_end = anchor + round((scene.frame_preview_end - anchor + 1) * ratio) - 1
                for marker in scene.timeline_markers:
                    marker.frame = anchor + round((marker.frame - anchor) * ratio)
                scene.render.fps = target_fps
            scene.frame_set(anchor + round((original_frame - anchor) * ratio))
            scene[conversion_key] = [source_fps, target_fps, anchor, original_end]
        except Exception as exc:
            settings.animation_status = f"转换中止：{exc}"
            self.report({'ERROR'}, settings.animation_status)
            return {'CANCELLED'}
        finally:
            bpy.ops.object.select_all(action='DESELECT')
            for obj in original_selected:
                if obj.name in scene.objects:
                    obj.select_set(True)
            if original_active and original_active.name in scene.objects:
                context.view_layer.objects.active = original_active

        warning = f"；{driver_warnings} 个驱动需人工检查" if driver_warnings else ""
        settings.animation_status = (
            f"完成：{len(targets)} 个对象，{actions} 个动作，{nla_strips} 个 NLA 片段，"
            f"先烘焙 {baked} 个；{source_fps}→{target_fps} FPS{warning}"
        )
        self.report({'INFO'}, settings.animation_status)
        return {'FINISHED'}


_FAN_POSE_BACKUP = "htt_toolbox_fan_closed_pose"
_FAN_LAST_CLOSED = "htt_toolbox_fan_last_closed"


def _fan_pose_context(context):
    obj = context.object
    if context.mode != 'POSE' or obj is None or obj.type != 'ARMATURE':
        return None, []
    bones = list(context.selected_pose_bones or [])
    bones.sort(key=lambda bone: _natural_filename_key(bone.name),
               reverse=context.scene.htt_toolbox.fan_reverse_order)
    return obj, bones


def _fan_selection_issue(obj, bones):
    if any(bone.id_data != obj for bone in bones):
        return "跨骨架选择，请只选当前扇子骨架的扇骨"
    selected = {bone.name for bone in bones}
    for bone in bones:
        parent = bone.parent
        while parent:
            if parent.name in selected:
                return "扇骨存在父子关系，请取消选择扇柄或总控父骨"
            parent = parent.parent
    return ""


def _fan_snapshot(bones):
    return {
        "names": [bone.name for bone in bones],
        "matrices": [value for bone in bones for row in bone.matrix_basis for value in row],
    }


def _fan_matrices(backup):
    # Also accept the original 1.9.4/1.9.5 layout. Validate before touching any bone.
    try:
        names = list(backup["names"])
        values = list(backup["matrices"])
        if (len(names) < 2 or not all(isinstance(name, str) for name in names)
                or len(set(names)) != len(names) or len(values) != 16 * len(names)
                or not all(math.isfinite(value) for value in values)):
            return None
        return {name: Matrix([values[i:i+4] for i in range(start, start+16, 4)])
                for name, start in zip(names, range(0, len(values), 16))}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _fan_already_closed(obj, bones):
    # Comparing the pose, as well as the names, allows a later manually opened pose.
    previous = _fan_matrices(obj.get(_FAN_LAST_CLOSED))
    if not previous or previous.keys() != {bone.name for bone in bones}:
        return False
    return all(abs(a - b) < 1e-5 for bone in bones
               for row, saved in zip(bone.matrix_basis, previous[bone.name])
               for a, b in zip(row, saved))


class HTT_OT_expand_fan(Operator):
    bl_idname = "htt_toolbox.expand_fan"
    bl_label = "一键展开扇子"
    bl_description = "姿态模式下选中全部扇骨；自动保存当前闭合姿态，再按骨骼名称数字顺序均匀展开，不插入关键帧"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj, bones = _fan_pose_context(context)
        return obj is not None and len(bones) >= 2

    def execute(self, context):
        obj, bones = _fan_pose_context(context)
        if obj is None or len(bones) < 2:
            self.report({'WARNING'}, "请在姿态模式选中至少两根扇骨")
            return {'CANCELLED'}
        issue = _fan_selection_issue(obj, bones)
        if issue:
            self.report({'WARNING'}, issue)
            return {'CANCELLED'}
        backup = obj.get(_FAN_POSE_BACKUP)
        if backup is None:
            obj[_FAN_POSE_BACKUP] = _fan_snapshot(bones)
            backup = obj[_FAN_POSE_BACKUP]
        closed_by_name = _fan_matrices(backup)
        if not closed_by_name:
            self.report({'WARNING'}, "闭合记录异常，请撤销或检查骨架的闭合记录")
            return {'CANCELLED'}
        if closed_by_name.keys() != {bone.name for bone in bones}:
            self.report({'WARNING'}, "已保存的闭合记录属于另一组扇骨；请先点“一键闭合扇子”再重新选择")
            return {'CANCELLED'}
        axis = context.scene.htt_toolbox.fan_rotation_axis
        total = context.scene.htt_toolbox.fan_spread_angle
        denominator = len(bones) - 1
        for index, bone in enumerate(bones):
            closed = closed_by_name[bone.name]
            bone.matrix_basis = closed @ Matrix.Rotation(total * index / denominator, 4, axis)
        context.view_layer.update()
        self.report({'INFO'}, f"已展开 {len(bones)} 根扇骨；总角度 {math.degrees(total):.1f}°")
        return {'FINISHED'}


class HTT_OT_close_fan(Operator):
    bl_idname = "htt_toolbox.close_fan"
    bl_label = "一键闭合扇子"
    bl_description = "有闭合记录时精确恢复；导入时已展开则选中全部扇骨，按当前角度、局部轴和顺序反向收拢；不插入关键帧"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj, bones = _fan_pose_context(context)
        return obj is not None and (_FAN_POSE_BACKUP in obj or len(bones) >= 2)

    def execute(self, context):
        obj, bones = _fan_pose_context(context)
        backup = obj.get(_FAN_POSE_BACKUP)
        if backup is None:
            if len(bones) < 2:
                self.report({'WARNING'}, "默认展开的扇子需要选中至少两根扇骨才能计算闭合姿态")
                return {'CANCELLED'}
            issue = _fan_selection_issue(obj, bones)
            if issue:
                self.report({'WARNING'}, issue)
                return {'CANCELLED'}
            if _fan_already_closed(obj, bones):
                self.report({'INFO'}, "该组扇骨已闭合，如需重试请先撤销上次闭合")
                return {'CANCELLED'}
            settings = context.scene.htt_toolbox
            total = settings.fan_spread_angle
            denominator = len(bones) - 1
            for index, bone in enumerate(bones):
                bone.matrix_basis = bone.matrix_basis @ Matrix.Rotation(
                    -total * index / denominator, 4, settings.fan_rotation_axis)
            context.view_layer.update()
            obj[_FAN_LAST_CLOSED] = _fan_snapshot(bones)
            self.report({'INFO'}, f"已从默认展开姿态闭合 {len(bones)} 根扇骨；之后可一键展开")
            return {'FINISHED'}
        # Restoring an existing snapshot must still work after a bad selection in older builds.
        closed = _fan_matrices(backup)
        if not closed:
            self.report({'WARNING'}, "闭合记录异常，已保留原记录，请检查骨架或撤销上次操作")
            return {'CANCELLED'}
        missing = next((name for name in closed if name not in obj.pose.bones), None)
        if missing is not None:
            self.report({'WARNING'}, f"找不到扇骨 {missing}，请恢复原骨名后重试，已保留闭合记录")
            return {'CANCELLED'}
        saved_bones = [obj.pose.bones[name] for name in closed]
        for bone in saved_bones:
            bone.matrix_basis = closed[bone.name]
        context.view_layer.update()
        obj[_FAN_LAST_CLOSED] = _fan_snapshot(saved_bones)
        del obj[_FAN_POSE_BACKUP]
        self.report({'INFO'}, f"已恢复闭合姿态：{len(saved_bones)} 根扇骨")
        return {'FINISHED'}


class HTT_PT_toolbox(Panel):
    bl_label = "HTT 工具箱"
    bl_idname = "HTT_PT_toolbox"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"

    def draw(self, context):
        pass


class HTT_PT_footer(Panel):
    bl_label = ""
    bl_idname = "HTT_PT_footer"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'HIDE_HEADER'}

    def draw(self, context):
        row = self.layout.row()
        row.label(text=f"© 2026 huatiti（HTT Toolbox v{ADDON_VERSION}）")


class HTT_PT_render_test(Panel):
    bl_label = "1. 渲染测试"
    bl_idname = "HTT_PT_render_test"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.htt_toolbox
        layout.prop(settings, "render_test_mode", expand=True)
        row = layout.row(align=True)
        row.prop(settings, "render_output_dir")
        row.operator("htt_toolbox.open_render_folder", text="打开", icon='FOLDER_REDIRECT')
        layout.prop(settings, "render_auto_open_folder")
        if settings.render_test_mode == 'SINGLE':
            layout.prop(settings, "render_test_frame")
            layout.operator("htt_toolbox.render_test", text="渲染单帧 PNG", icon='RENDER_STILL')
        else:
            row = layout.row(align=True)
            row.prop(settings, "render_range_start")
            row.prop(settings, "render_range_end")
            layout.prop(settings, "render_range_format", expand=True)
            label = "渲染 PNG 序列" if settings.render_range_format == 'PNG' else "渲染 MOV 视频"
            layout.operator("htt_toolbox.render_test", text=label, icon='RENDER_ANIMATION')
        layout.label(text="使用当前引擎与采样；完成后恢复项目输出设置", icon='INFO')
        layout.label(text=settings.render_test_status, icon='INFO')


class HTT_PT_png_sequence_to_mov(Panel):
    bl_label = "2. PNG 序列转 MOV"
    bl_idname = "HTT_PT_png_sequence_to_mov"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.htt_toolbox
        layout.label(text="选择外部 PNG 序列文件夹", icon='FILE_FOLDER')
        layout.prop(settings, "png_mov_source_dir")
        layout.operator("htt_toolbox.check_png_sequence", icon='VIEWZOOM')
        checked = settings.png_check_report
        if checked and settings.png_check_source == bpy.path.abspath(settings.png_mov_source_dir).strip():
            report = layout.box().column(align=True)
            for line in checked.splitlines():
                report.label(text=line)
        layout.prop(settings, "png_mov_output_path")
        row = layout.row(align=True)
        row.prop(settings, "png_mov_fps")
        if settings.png_mov_codec != 'PNG':
            row.prop(settings, "png_mov_scale")
        layout.prop(settings, "png_mov_codec", expand=True)
        if settings.png_mov_codec == 'PNG':
            layout.label(text="原尺寸、原像素、保留透明；不调色、不重编码", icon='INFO')
            layout.prop(settings, "png_mov_scale")
        else:
            layout.label(text="此编码不保留透明，请选 PNG 保留透明", icon='ERROR')
            layout.prop(settings, "png_mov_quality", expand=True)
        layout.prop(settings, "png_mov_missing_mode", expand=True)
        if settings.png_mov_codec != 'PNG':
            layout.prop(settings, "png_mov_background")
        layout.prop(settings, "png_mov_overwrite")
        layout.operator("htt_toolbox.png_sequence_to_mov", icon='RENDER_ANIMATION')
        layout.label(text="按文件名数字排序；当前工程和场景不会被修改", icon='INFO')
        if settings.png_mov_status:
            layout.label(text=settings.png_mov_status, icon='CHECKMARK')


class HTT_PT_animation_fps(Panel):
    bl_label = "3. 动画 30→60 FPS"
    bl_idname = "HTT_PT_animation_fps"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.htt_toolbox
        layout.label(text="保持动画时长不变，生成更多渲染帧", icon='ANIM')
        row = layout.row(align=True)
        row.prop(settings, "animation_source_fps")
        row.prop(settings, "animation_target_fps")
        layout.operator("htt_toolbox.scan_animation_targets", icon='VIEWZOOM')
        if settings.animation_targets:
            layout.template_list(
                "HTT_UL_animation_targets", "", settings, "animation_targets",
                settings, "animation_target_index", rows=min(7, max(3, len(settings.animation_targets))),
            )
            active_index = min(settings.animation_target_index, len(settings.animation_targets) - 1)
            active_item = settings.animation_targets[active_index]
            detail = layout.box()
            detail.label(text=f"对象：{active_item.object_name}（{active_item.object_type}）")
            detail.label(text=f"检测：{active_item.reason}")
            row = layout.row(align=True)
            op = row.operator("htt_toolbox.select_animation_targets", text="全部勾选")
            op.enabled = True
            op = row.operator("htt_toolbox.select_animation_targets", text="全部取消")
            op.enabled = False
            layout.prop(settings, "animation_scale_scene")
            layout.operator("htt_toolbox.convert_animation_fps", icon='TIME')
        layout.label(text="普通关键帧和 NLA 可直接转换；约束/驱动建议烘焙", icon='INFO')
        layout.label(text="逐帧断续动作可先烘焙；会增加关键帧", icon='INFO')
        layout.label(text="模拟缓存、视频、声音不会自动补帧，需重新检查", icon='ERROR')
        if settings.animation_status:
            box = layout.box()
            for line in settings.animation_status.splitlines():
                box.label(text=line, icon='INFO')


class HTT_PT_shadow_check(Panel):
    bl_label = "4. 最终画面阴影检查"
    bl_idname = "HTT_PT_shadow_check"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.htt_toolbox
        layout.label(text="无需选择物体，按最终相机检查整幅画面", icon='CAMERA_DATA')
        row = layout.row(align=True)
        row.prop(settings, "shadow_check_start")
        row.prop(settings, "shadow_check_end")
        layout.prop(settings, "shadow_check_quality", expand=True)
        layout.prop(settings, "shadow_flicker_sensitivity")
        layout.operator("htt_toolbox.check_shadow_fast", text="无渲染快速检查", icon='PLAY')
        layout.operator("htt_toolbox.check_shadow_range", text="最终渲染确认（较慢）", icon='RENDER_STILL')
        layout.label(text="先快速检查；最终确认才会实际渲染", icon='INFO')
        if settings.shadow_check_status:
            layout.label(text=settings.shadow_check_status, icon='TIME')
        if settings.shadow_check_report:
            result = layout.box()
            for line in settings.shadow_check_report.splitlines():
                icon = 'ERROR' if line.startswith("[警告]") else ('INFO' if line.startswith("[处理]") else 'CHECKMARK')
                result.label(text=line, icon=icon)

            fixes = layout.box()
            fixes.label(text="修改选项（按推荐顺序）", icon='TOOL_SETTINGS')
            fixes.label(text="1. 优先：增加显存中的阴影池", icon='MEMORY')
            op = fixes.operator("htt_toolbox.apply_shadow_fix", text="阴影池提升一级", icon='ADD')
            op.action = 'POOL'

            fixes.separator()
            fixes.label(text="2. 其次：降低全局阴影分辨率", icon='IMAGE_DATA')
            fixes.prop(settings, "shadow_resolution_target")
            op = fixes.operator("htt_toolbox.apply_shadow_fix", text="应用阴影分辨率", icon='CHECKMARK')
            op.action = 'RESOLUTION'

            alternatives = fixes.column(align=True)
            alternatives.label(text="备选（会改变画面，请先选择次要灯光）", icon='ERROR')
            op = alternatives.operator("htt_toolbox.apply_shadow_fix", text="关闭体积阴影")
            op.action = 'VOLUMETRIC'
            op = alternatives.operator("htt_toolbox.apply_shadow_fix", text="关闭所选灯光投影")
            op.action = 'LIGHT_SHADOW'
            op = alternatives.operator("htt_toolbox.apply_shadow_fix", text="关闭所选灯光抖动")
            op.action = 'LIGHT_JITTER'

            row = fixes.row(align=True)
            row.operator("htt_toolbox.restore_shadow_fixes", icon='LOOP_BACK')
            row.operator("htt_toolbox.check_shadow_range", text="重新检查", icon='FILE_REFRESH')


class HTT_PT_model_changes(Panel):
    bl_label = "6. 模型变动"
    bl_idname = "HTT_PT_model_changes"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.label(text="展开贴地或模型专用工具", icon='MOD_ARMATURE')


class HTT_PT_fan_model(Panel):
    bl_label = "扇子"
    bl_idname = "HTT_PT_fan_model"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_model_changes"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        settings = context.scene.htt_toolbox
        layout.label(text="姿态模式：选中全部扇骨", icon='BONE_DATA')
        layout.prop(settings, "fan_spread_angle")
        row = layout.row(align=True)
        row.prop(settings, "fan_rotation_axis", expand=True)
        layout.prop(settings, "fan_reverse_order")
        row = layout.row(align=True)
        row.operator("htt_toolbox.expand_fan", icon='TRIA_RIGHT')
        row.operator("htt_toolbox.close_fan", icon='LOOP_BACK')
        obj, bones = _fan_pose_context(context)
        if obj is None:
            layout.label(text="请选中骨架并进入姿态模式", icon='INFO')
        elif len(bones) < 2 and _FAN_POSE_BACKUP not in obj:
            layout.label(text="请选中至少两根扇骨", icon='INFO')
        elif _FAN_POSE_BACKUP in obj:
            layout.label(text="已保存闭合姿态，可一键恢复", icon='CHECKMARK')
        else:
            issue = _fan_selection_issue(obj, bones)
            if issue:
                layout.label(text=issue, icon='ERROR')
            else:
                layout.label(text=f"已选中 {len(bones)} 根扇骨", icon='CHECKMARK')
        layout.label(text="仅选扇骨，排除扇柄和总控骨", icon='INFO')
        layout.label(text="按名称数字排序；负角度可反向展开", icon='INFO')


class HTT_PT_highlight_control(Panel):
    bl_label = "5. 灯光对准与高光亮斑处理"
    bl_idname = "HTT_PT_highlight_control"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "htt工具箱"
    bl_parent_id = "HTT_PT_toolbox"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        aim.draw(layout, context)
        light_preview.draw(layout, context)
        row = layout.row(align=True)
        row.operator("htt_toolbox.select_processed_lights")
        row.operator("htt_toolbox.select_processed_walls")
        layout.label(text="方案一：选择非金属原理化材质的墙面", icon='MATERIAL')
        layout.operator("htt_toolbox.remove_selected_highlights", icon='SHADING_SOLID')
        layout.operator("htt_toolbox.restore_selected_highlights", icon='LOOP_BACK')
        layout.separator()
        layout.label(text="方案二：选择造成亮斑的灯光", icon='LIGHT')
        layout.operator("htt_toolbox.remove_selected_light_highlights", icon='LIGHT')
        layout.operator("htt_toolbox.restore_selected_light_highlights", icon='LOOP_BACK')
        layout.separator()
        layout.label(text="方案三：同时选择一盏灯和目标物体", icon='LINKED')
        layout.operator("htt_toolbox.exclude_light_receivers", icon='UNLINKED')
        layout.operator("htt_toolbox.restore_light_receivers", icon='LOOP_BACK')
        layout.label(text="会排除该灯的整体影响，不只排除高光", icon='ERROR')
        if bpy.app.version < (4, 5, 0):
            layout.label(text="4.5 以下仅支持 Cycles 渲染器", icon='INFO')
        else:
            layout.label(text="4.5 及以上支持 Eevee 和 Cycles", icon='INFO')
        layout.label(text="优先推荐修改灯光，不影响物体材质", icon='INFO')


classes = (
    HTT_AnimationTarget,
    HTT_ToolboxSettings,
    HTT_UL_animation_targets,
    *sequence_check.classes,
    HTT_OT_png_sequence_to_mov,
    HTT_OT_scan_animation_targets,
    HTT_OT_select_animation_targets,
    HTT_OT_convert_animation_fps,
    HTT_OT_open_render_folder,
    HTT_OT_render_test,
    HTT_OT_check_shadow_range,
    HTT_OT_check_shadow_fast,
    HTT_OT_apply_shadow_fix,
    HTT_OT_restore_shadow_fixes,
    *lighting.classes,
    *aim.classes,
    *ground.classes,
    *light_preview.classes,
    HTT_OT_expand_fan,
    HTT_OT_close_fan,
    HTT_PT_toolbox,
    HTT_PT_render_test,
    HTT_PT_png_sequence_to_mov,
    HTT_PT_animation_fps,
    HTT_PT_shadow_check,
    HTT_PT_highlight_control,
    HTT_PT_model_changes,
    ground.HTT_PT_ground,
    HTT_PT_fan_model,
    HTT_PT_footer,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.htt_toolbox = PointerProperty(type=HTT_ToolboxSettings)


def unregister():
    if hasattr(bpy.types.Scene, "htt_toolbox"):
        del bpy.types.Scene.htt_toolbox
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()

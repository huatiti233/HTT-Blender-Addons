"""Read-only PNG sequence checks for the MOV panel."""
from collections import Counter
import os
import struct
import time
import zlib

import bpy


_BIT_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}


def png_filenames(source_dir):
    from . import _natural_filename_key
    with os.scandir(source_dir) as entries:
        return sorted((f.name for f in entries if f.name.lower().endswith('.png') and f.is_file()),
                      key=_natural_filename_key)


def _png_header(path):
    """Only read IHDR and chunk headers. tRNS must precede image data."""
    with open(path, 'rb') as file:
        header = file.read(33)
        if (len(header) != 33 or header[:16] != b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR'
                or zlib.crc32(header[12:29]) != int.from_bytes(header[29:], 'big')):
            raise ValueError('IHDR')
        w, h, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', header[16:29])
        if (not w or not h or depth not in _BIT_DEPTHS.get(color, ())
                or compression or filtering or interlace > 1):
            raise ValueError('IHDR')
        alpha = 'Alpha' if color in (4, 6) else '无'
        for _ in range(64):
            chunk = file.read(8)
            if len(chunk) != 8:
                raise ValueError('PNG 文件头截断')
            size, tag = struct.unpack('>I4s', chunk)
            if tag == b'IDAT':
                return (w, h, depth, color), alpha
            if tag in (b'IEND', b'IHDR') or size > 0x7fffffff:
                raise ValueError('PNG 数据块异常')
            if tag == b'tRNS':
                if not ((color == 0 and size == 2) or (color == 2 and size == 6)
                        or (color == 3 and 1 <= size <= 256)):
                    raise ValueError('tRNS')
                alpha = 'tRNS'
            file.seek(size + 4, os.SEEK_CUR)
        return (w, h, depth, color), '未知'


def _number_report(names):
    from . import _png_frame_number
    numbers = [_png_frame_number(name) for name in names]
    counts = Counter(numbers)
    missing_suffix = counts.pop(None, 0)
    duplicates = [str(n) for n, count in counts.items() if count > 1]
    if duplicates:
        sample = ', '.join(duplicates[:3]) + ('…' if len(duplicates) > 3 else '')
        yield f"[警告] 重复编号 {len(duplicates)} 个（{sample}）"
        yield "[处理] 重号也会写入，请核对文件名"
    if missing_suffix:
        yield f"[警告] {missing_suffix} 张无尾号，转换不补帧"
        yield "[处理] 统一以帧号结尾后再检查缺号"
        return
    # Mirror HOLD's positive gaps in conversion order. Never expand large ranges.
    missing, examples, backwards = 0, [], False
    for left, right in zip(numbers, numbers[1:]):
        backwards |= right < left
        if right > left + 1:
            missing += right - left - 1
            if len(examples) < 3:
                examples.append(str(left + 1) if right == left + 2 else f"{left+1}–{right-1}")
            elif len(examples) == 3:
                examples.append('…')
    if backwards:
        yield "[警告] 文件名排序后编号倒退"
        yield "[处理] 检查目录是否混入其他序列"
    if missing:
        yield f"[警告] 缺号 {missing} 个（{', '.join(examples)}）"
        if len(names) + missing > 100000:
            yield "[处理] 补帧后超过 10 万帧，请选跳过缺号"
        else:
            yield "[处理] 补齐或选择缺帧处理方式"
    elif not duplicates and not backwards:
        yield f"[通过] 编号 {numbers[0]}–{numbers[-1]} 连续"


def _scan(source_dir, names):
    lines = [f"共 {len(names)} 张 PNG", *_number_report(names)]
    first = None
    alpha = Counter()
    errors = Counter()
    samples = {}
    for index, name in enumerate(names):
        yield index
        try:
            header, channel = _png_header(os.path.join(source_dir, name))
            alpha[channel] += 1
            if first is None:
                first = header
                lines[0] += f" · {first[0]}×{first[1]} · {first[2]} 位"
            if max(header[:2]) > 65535:
                reason = "尺寸超出 MOV 限制"
            elif header == first:
                continue
            else:
                reason = "尺寸不同" if header[:2] != first[:2] else "位深或类型不同"
        except (OSError, ValueError):
            reason = "坏头或无法读取"
        errors[reason] += 1
        samples.setdefault(reason, name if len(name) <= 22 else name[:8] + "…" + name[-12:])
    for reason, count in errors.items():
        lines.append(f"[警告] {reason} {count} 张")
        lines.append(f"例如 {samples[reason]}")
        lines.append("[处理] 无损封装前请统一规格" if "不同" in reason else "[处理] 重新导出异常帧")
    if alpha:
        lines.append("透明信息 " + " · ".join(f"{key} {count}" for key, count in alpha.items()))
        lines.append("只查文件头，未检查像素或实际透明度")
    return lines


class HTT_OT_check_png_sequence(bpy.types.Operator):
    bl_idname = 'htt_toolbox.check_png_sequence'
    bl_label = "检查 PNG 序列"
    bl_description = "只读所选目录的文件名和 PNG 头，检查缺号、重号、尺寸和透明信息，不渲染、不改原图"
    _timer = None

    @classmethod
    def poll(cls, context):
        return not any(op.bl_idname in {cls.bl_idname, 'HTT_TOOLBOX_OT_check_png_sequence'}
                       for window in context.window_manager.windows
                       for op in getattr(window, "modal_operators", ()))

    def _finish(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        self._scan_iter.close()
        if context.area:
            context.area.tag_redraw()

    def cancel(self, context):
        self._finish(context)
        try:
            if self._settings.png_check_source == self._source:
                self._settings.png_check_report = "已取消检查"
        except ReferenceError:
            pass

    def modal(self, context, event):
        if event.type == 'ESC' or context.scene != self._scene:
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if bpy.path.abspath(self._settings.png_mov_source_dir).strip() != self._source:
            self.cancel(context)
            return {'CANCELLED'}
        return self._advance(context)

    def _advance(self, context):
        # Use short batches on the UI thread. No Blender API on worker threads.
        deadline = time.monotonic() + 0.012
        try:
            while True:
                processed = next(self._scan_iter)
                if self._timer is not None and time.monotonic() >= deadline:
                    self._settings.png_check_report = f"已检查 {processed}/{self._total} 张，Esc 取消"
                    if context.area:
                        context.area.tag_redraw()
                    return {'RUNNING_MODAL'}
        except StopIteration as done:
            lines = done.value
        except (OSError, ValueError, OverflowError) as exc:
            self._finish(context)
            self._settings.png_check_report = f"检查中断。{exc}"
            self.report({'WARNING'}, self._settings.png_check_report)
            return {'CANCELLED'}
        self._finish(context)
        self._settings.png_check_report = "\n".join(lines)
        warning = next((line for line in lines if line.startswith("[警告]")), None)
        self.report({'WARNING'} if warning else {'INFO'}, warning or lines[0])
        return {'FINISHED'}

    def execute(self, context):
        settings = context.scene.htt_toolbox
        source = bpy.path.abspath(settings.png_mov_source_dir).strip()
        settings.png_check_source = source
        try:
            if not source or not os.path.isdir(source):
                raise ValueError("请选择有效的 PNG 序列目录")
            names = png_filenames(source)
            if not names:
                raise ValueError("目录中没有 PNG 文件")
        except (ValueError, OSError) as exc:
            settings.png_check_report = str(exc)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self._settings = settings
        self._scene = context.scene
        self._source = source
        self._total = len(names)
        self._scan_iter = _scan(source, names)
        if not bpy.app.background and len(names) > 64:
            self._timer = context.window_manager.event_timer_add(0.03, window=context.window)
            context.window_manager.modal_handler_add(self)
            settings.png_check_report = f"准备检查 {self._total} 张，Esc 取消"
            return {'RUNNING_MODAL'}
        return self._advance(context)


classes = (HTT_OT_check_png_sequence,)

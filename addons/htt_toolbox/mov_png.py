"""QuickTime PNG muxer: copies PNG bytes, never decodes or transforms pixels."""
import os
import struct
import tempfile


def _atom(kind, data):
    return struct.pack('>I4s', len(data) + 8, kind) + data


def _full(kind, data, flags=0):
    return _atom(kind, struct.pack('>I', flags) + data)


_MATRIX = struct.pack('>9I', 65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824)


def _header(path):
    with open(path, 'rb') as stream:
        data = stream.read(33)
    if len(data) != 33 or data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
        raise ValueError('不是有效 PNG：' + os.path.basename(path))
    width, height, depth, color = struct.unpack('>IIBB', data[16:26])
    if not (0 < width <= 65535 and 0 < height <= 65535):
        raise ValueError('MOV PNG 尺寸必须在 1–65535 范围内')
    return width, height, depth, color


def write_movie(source_dir, filenames, output_path, fps, overwrite=False, cancel=None, progress=None):
    """Losslessly wrap equal-sized PNG frames. Original alpha/bit depth retained.

    Output is atomically committed only after all frames are copied successfully.
    """
    if not filenames or fps <= 0:
        raise ValueError('需要至少一帧和有效帧率')
    if os.path.exists(output_path) and not overwrite:
        raise FileExistsError('输出文件已存在')
    paths = [os.path.join(source_dir, name) for name in filenames]
    width, height, depth, color = _header(paths[0])
    sizes = []
    for path in paths:
        if cancel is not None and cancel.is_set():
            raise InterruptedError('已取消无损封装')
        if _header(path) != (width, height, depth, color):
            raise ValueError('PNG 序列尺寸、位深及颜色类型必须一致：' + os.path.basename(path))
        size = os.path.getsize(path)
        if size > 0xffffffff:
            raise ValueError('单帧 PNG 不能超过 4 GB')
        sizes.append(size)
    count = len(paths)
    ftyp = _atom(b'ftyp', b'qt  ' + struct.pack('>I', 0) + b'qt  ')
    offsets = []
    cursor = len(ftyp) + 16
    for size in sizes:
        offsets.append(cursor)
        cursor += size
    mvhd = _full(b'mvhd', struct.pack('>4I', 0, 0, fps, count)
        + struct.pack('>IHH', 65536, 256, 0) + bytes(8) + _MATRIX + bytes(24) + struct.pack('>I', 2))
    tkhd = _full(b'tkhd', struct.pack('>5I', 0, 0, 1, 0, count) + bytes(8)
        + struct.pack('>4H', 0, 0, 0, 0) + _MATRIX
        + struct.pack('>2I', width << 16, height << 16), flags=3)
    mdhd = _full(b'mdhd', struct.pack('>4I2H', 0, 0, fps, count, 0, 0))
    hdlr = _full(b'hdlr', bytes(4) + b'vide' + bytes(12) + b'PNG Video\0')
    vmhd = _full(b'vmhd', bytes(8), flags=1)
    dref = _full(b'dref', struct.pack('>I', 1) + _full(b'url ', b'', flags=1))
    dinf = _atom(b'dinf', dref)
    compressor = b'PNG'
    sample = bytes(6) + struct.pack('>H', 1) + bytes(16)
    sample += struct.pack('>2H2IIH', width, height, 72 << 16, 72 << 16, 0, 1)
    sample += bytes([len(compressor)]) + compressor + bytes(31-len(compressor))
    sample += struct.pack('>Hh', 32 if color in (4, 6) else 24, -1)
    stsd = _full(b'stsd', struct.pack('>I', 1) + _atom(b'png ', sample))
    stts = _full(b'stts', struct.pack('>3I', 1, count, 1))
    stsc = _full(b'stsc', struct.pack('>4I', 1, 1, 1, 1))
    stsz = _full(b'stsz', struct.pack('>2I', 0, count) + b''.join(struct.pack('>I', n) for n in sizes))
    co64 = _full(b'co64', struct.pack('>I', count) + b''.join(struct.pack('>Q', n) for n in offsets))
    stbl = _atom(b'stbl', stsd + stts + stsc + stsz + co64)
    moov = _atom(b'moov', mvhd + _atom(b'trak', tkhd + _atom(b'mdia', mdhd + hdlr + _atom(b'minf', vmhd + dinf + stbl))))
    fd, staging = tempfile.mkstemp(prefix='.htt_png_mov_', suffix='.mov', dir=os.path.dirname(output_path))
    try:
        with os.fdopen(fd, 'wb') as target:
            target.write(ftyp)
            target.write(struct.pack('>I4sQ', 1, b'mdat', 16 + sum(sizes)))
            for index, (path, size) in enumerate(zip(paths, sizes), 1):
                copied = 0
                with open(path, 'rb') as source:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise InterruptedError('已取消无损封装')
                        chunk = source.read(1024*1024)
                        if not chunk:
                            break
                        copied += len(chunk)
                        target.write(chunk)
                if copied != size:
                    raise OSError('转换期间 PNG 文件发生变化：' + os.path.basename(path))
                if progress is not None:
                    progress[0] = index
            target.write(moov)
        if cancel is not None and cancel.is_set():
            raise InterruptedError('已取消无损封装')
        if overwrite:
            os.replace(staging, output_path)
        else:
            # Windows rename refuses an existing target, including a race.
            os.rename(staging, output_path)
    finally:
        if os.path.isfile(staging):
            os.remove(staging)
    return width, height, count

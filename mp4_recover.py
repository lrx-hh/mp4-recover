#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
恢复 moov 丢失的 MP4 视频（拆流重装法）

适用：录制过程中断电/卡机，MP4 缺 moov 索引，但 mdat 数据完整。
原理：定位 mdat → 拆出 AVCC 格式的 H.264 → 转 Annex-B → ffmpeg 重新封装。

用法：
    python mp4_recover.py 损坏文件.mp4 --ref 参考文件.mp4 --out 输出.mp4 [--fps 30]

    --ref  可选，同款设备录的完好文件，用于提取 SPS/PPS 和编码参数
    --fps  录制帧率（默认 30），裸流无时间戳，必须给对否则变速
    --out  输出路径，默认 <源文件>_fixed.mp4

安全提示：运行前请先把损坏文件原样复制一份到别的盘，所有操作都在副本上做。

依赖：Python 3.6+；ffmpeg（自动探测 imageio_ffmpeg，也可用 --ffmpeg 指定）。
"""

import argparse
import os
import struct
import subprocess
import sys


# ---------------- 顶层 box 扫描 ----------------

def scan_atoms(path):
    """扫描 MP4 顶层 box，返回 [(offset, size, type)]"""
    size = os.path.getsize(path)
    atoms = []
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            sz = struct.unpack(">I", hdr[:4])[0]   # 注意取 [0]，不是整个 tuple
            typ = hdr[4:8].decode("latin1")
            header_size = 8
            if sz == 1:                              # 64 位 size
                ext = f.read(8)
                if len(ext) != 8:
                    break
                sz = struct.unpack(">Q", ext)[0]
                header_size = 16
            elif sz == 0:                            # size=0 → 延伸到文件末尾
                sz = size - pos
            if sz < header_size or pos + sz > size:
                print(f"异常 atom: offset={pos} size={sz} type={typ}")
                break
            atoms.append((pos, sz, typ))
            pos += sz
    return atoms


# ---------------- SPS/PPS 提取 ----------------

def parse_avcc_content(c):
    """解析 avcC box 的 content（"avcC" 4 字节之后），返回 (sps_list, pps_list)"""
    p = 4                        # 跳过 version/profile/compat/level
    if c[p] != 0xFF:
        raise RuntimeError("avcC 格式异常（未找到 0xFF 标志）")
    p += 1
    num_sps = c[p] & 0x1F
    p += 1
    sps_list = []
    for _ in range(num_sps):
        n = struct.unpack(">H", c[p:p+2])[0]
        p += 2
        sps_list.append(c[p:p+n]); p += n
    num_pps = c[p]; p += 1
    pps_list = []
    for _ in range(num_pps):
        n = struct.unpack(">H", c[p:p+2])[0]
        p += 2
        pps_list.append(c[p:p+n]); p += n
    return sps_list, pps_list


def extract_sps_pps(ref_path):
    """从参考文件的 moov 里提取 SPS/PPS（直接在 moov 中定位 avcC 字符串）"""
    atoms = scan_atoms(ref_path)
    moov = next((a for a in atoms if a[2] == "moov"), None)
    if moov is None:
        raise RuntimeError("参考文件里找不到 moov")
    moov_off, moov_size, _ = moov
    with open(ref_path, "rb") as f:
        f.seek(moov_off)
        moov_data = f.read(moov_size)
    i = moov_data.find(b"avcC")
    if i < 0:
        raise RuntimeError("参考文件里找不到 avcC")
    return parse_avcc_content(moov_data[i + 4:])


# ---------------- AVCC 解析 ----------------

VALID_NAL_TYPES = (1, 5, 6, 7, 8, 9, 12)  # 录屏常见的 NAL 类型


def is_aud(f, pos):
    """严格识别 AUD：长度2 + NAL头0x09 + payload低5位=0x10"""
    f.seek(pos)
    b = f.read(6)
    if len(b) < 6:
        return False
    if b[0:4] != b"\x00\x00\x00\x02" or b[4] != 0x09:
        return False
    return (b[5] & 0x1F) == 0x10


def parse_avcc_sample(f, pos, limit):
    """解析一个 AVCC sample，返回 (size, is_key, annexb)；失败返回 None"""
    start = pos
    nals = []
    is_key = False
    f.seek(pos)
    l0 = struct.unpack(">I", f.read(4))[0]
    if l0 != 2:                          # 首个 NAL 应是长度 2 的 AUD
        return None
    f.read(2)                            # 跳过 AUD 的 2 字节
    pos += 6
    while pos + 4 <= limit:
        f.seek(pos)
        ln = struct.unpack(">I", f.read(4))[0]
        if ln == 0 or ln > 4000000:
            break
        if pos + 4 + ln > limit:         # 边界保护，防止越界
            break
        hdr_b = f.read(1)
        if not hdr_b:
            break
        hdr = hdr_b[0]
        if hdr & 0x80:                   # forbidden_zero_bit 必须为 0
            break
        nal_type = hdr & 0x1F
        if nal_type not in VALID_NAL_TYPES:   # 类型白名单，防误吞 AAC
            break
        if nal_type == 5:
            is_key = True
        payload = f.read(ln - 1)
        if len(payload) != ln - 1:
            break
        nals.append(bytes([hdr]) + payload)
        pos += 4 + ln
        if is_aud(f, pos):               # 遇到下一个 AUD，本帧结束
            break
    if not nals:
        return None
    annexb = b"".join(b"\x00\x00\x00\x01" + n for n in nals)
    return (pos - start, is_key, annexb)


# ---------------- ffmpeg ----------------

def find_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return "ffmpeg"


# ---------------- 主流程 ----------------

def recover(src, ref, out, fps, ffmpeg):
    src_size = os.path.getsize(src)
    print(f"源文件: {src} ({src_size/1024/1024:.0f}MB)")

    # 1. 定位 mdat
    atoms = scan_atoms(src)
    mdat = next((a for a in atoms if a[2] == "mdat"), None)
    if mdat is None:
        raise RuntimeError("找不到 mdat box")
    mdat_off, mdat_size, _ = mdat
    print(f"mdat: offset={mdat_off} size={mdat_size}")

    # 2. 提取 SPS/PPS（若给了参考文件）
    sps_pps = b""
    if ref:
        sps_list, pps_list = extract_sps_pps(ref)
        sps_pps = b"".join(b"\x00\x00\x00\x01" + s for s in sps_list + pps_list)
        print(f"SPS/PPS: {len(sps_list)} SPS + {len(pps_list)} PPS")
    else:
        print("警告: 未提供参考文件，输出裸流将缺少 SPS/PPS，解码可能失败")

    # 3. 在 mdat 前部搜索第一个 AUD（不写死偏移）
    f = open(src, "rb")
    pos = mdat_off + 8
    scan_end = min(pos + 1024 * 1024, src_size - 6)
    while pos < scan_end and not is_aud(f, pos):
        pos += 1
    if pos >= scan_end:
        raise RuntimeError("mdat 前 1MB 内找不到 AUD，可能不是 AVCC 格式")
    print(f"第一个 AUD: offset={pos}")

    # 4. 提取视频帧
    h264_path = out.rsplit(".", 1)[0] + ".h264"
    fv = open(h264_path, "wb")
    if sps_pps:
        fv.write(sps_pps)                # 开头写一次 SPS+PPS
    frames = keyframes = 0
    last_printed = -1
    while pos < src_size - 8:
        if is_aud(f, pos):
            r = parse_avcc_sample(f, pos, src_size)
            if r is None:                # 解析失败，前移一位继续搜
                pos += 1
                continue
            size, is_key, annexb = r
            if is_key and sps_pps:
                fv.write(sps_pps)        # 关键帧前也插，保证 seek 后能解码
            fv.write(annexb)
            frames += 1
            keyframes += is_key
            pos += size
        else:
            # 音频/其他数据：读大块在内存里找下一个 AUD，避免逐字节 seek 过慢
            f.seek(pos)
            block = f.read(1 * 1024 * 1024)
            if not block:
                break
            idx = block.find(b"\x00\x00\x00\x02\x09")
            next_aud = -1
            while idx >= 0:
                if idx + 5 < len(block) and (block[idx + 5] & 0x1F) == 0x10:
                    next_aud = idx
                    break
                idx = block.find(b"\x00\x00\x00\x02\x09", idx + 1)
            pos += next_aud if next_aud >= 0 else len(block)
        if frames != last_printed and frames % 10000 == 0:
            print(f"  {frames} 帧 / {keyframes} 关键帧 / {pos/1024/1024:.0f}MB")
            last_printed = frames
    fv.close()
    f.close()
    print(f"提取完成: {frames} 帧 ({keyframes} 关键帧) -> {h264_path}")

    # 5. ffmpeg 封装
    cmd = [ffmpeg, "-y", "-f", "h264", "-framerate", str(fps),
           "-i", h264_path, "-c", "copy", out]
    print("封装: " + " ".join(cmd))
    subprocess.run(cmd, check=True)
    print(f"输出: {out}")


def main():
    ap = argparse.ArgumentParser(description="恢复 moov 丢失的 MP4 视频")
    ap.add_argument("src", help="损坏的 mp4 文件")
    ap.add_argument("--ref", help="参考文件（同款设备录的完好 mp4）")
    ap.add_argument("--out", help="输出 mp4 路径（默认 <src>_fixed.mp4）")
    ap.add_argument("--fps", type=float, default=30, help="录制帧率（默认 30）")
    ap.add_argument("--ffmpeg", default=None, help="ffmpeg 路径（默认自动探测）")
    args = ap.parse_args()

    out = args.out or (args.src.rsplit(".", 1)[0] + "_fixed.mp4")
    ffmpeg = args.ffmpeg or find_ffmpeg()
    recover(args.src, args.ref, out, args.fps, ffmpeg)


if __name__ == "__main__":
    main()

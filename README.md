# mp4-recover

恢复因断电、卡机导致 moov 丢失的 MP4 视频（拆流重装法）。

## 原理

MP4 由「数据（mdat）+ 索引（moov）」两段构成。moov 在录制结束时才写入文件末尾，录制中途断电或卡机会留下「有 mdat、没 moov」的文件：数据完整，但缺少索引无法播放。

本工具不重建 moov，而是从 mdat 中拆出 H.264 原始流，转为 Annex-B 格式，再由 ffmpeg 重新封装。

```
损坏文件.mp4 --定位 mdat--> 拆 AVCC H.264 --转 Annex-B--> ffmpeg 封装 --> 修复后.mp4
                              ^
参考文件.mp4 --提取 SPS/PPS---|
```

## 用法

```bash
python mp4_recover.py 损坏文件.mp4 --ref 参考文件.mp4 --out 输出.mp4 --fps 30
```

| 参数 | 说明 |
|------|------|
| `src` | 损坏的 mp4 文件（位置参数） |
| `--ref` | 同设备录制的完好 mp4，用于提取 SPS/PPS |
| `--out` | 输出路径，默认 `<源文件>_fixed.mp4` |
| `--fps` | 录制帧率（默认 30），裸流无时间戳，必须给对否则变速 |
| `--ffmpeg` | ffmpeg 路径，默认自动探测 imageio-ffmpeg |

## 依赖

- Python 3.6+
- ffmpeg（`pip install imageio-ffmpeg` 自带）

## 注意事项

1. 运行前先将损坏文件原样备份到其他磁盘。
2. `--fps` 必须与原始录制一致，否则成片会变速。
3. SPS/PPS 依赖同设备录制的完好参考文件；无参考文件时裸流无法解码。
4. 仅恢复视频，音频（raw AAC，无 ADTS 头）需另行处理。

## 适用范围

- 适用：AVCC 封装（每 NAL 前 4 字节长度前缀）的 H.264，即绝大多数 MP4 内部格式。
- 不适用：Annex-B 封装、H.265/HEVC、moov 之外的其他 box 也损坏的情况。

## 实测

- Windows 11 截图工具卡机丢失 moov 的 16.8 GB 录屏，完整恢复 2 小时 8 分 50 秒，2560x1600 @ 30 fps。

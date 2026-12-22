# 轻扫 · 第三方组件与许可

轻扫的原创部分按 [AGPL-3.0-only](LICENSE) 授权。各第三方组件和模型的版权归各自权利人所有，适用各自的许可。

本仓库提供源码、安装脚本、示例和测试。[安装脚本](setup.cmd)从 NuGet 获取 Python，再从 PyPI 获取 [30 个固定版本的包](requirements.txt)。仓库不附带 Python 运行环境、预编译包或 OCR 模型权重。下列说明对应 Windows x64 版本。

## PDF、图像和界面

| 组件 | 版本 | 许可与来源 |
| --- | --- | --- |
| pymupdf | 2.0 | [PyMuPDF](https://pypi.org/project/pymupdf/2.0/) 和 MuPDF 由 Artifex 提供。轻扫采用其 GNU AGPLv3 开源授权。商业授权由 [Artifex](https://artifex.com/licensing) 另行提供。 |
| pymupdf-layout | 2.0 | 兼容升级用的空包，原有功能已并入 PyMuPDF。见包内 `METADATA`。 |
| pymupdf4llm | 2.0 | 兼容升级用的空包，原有功能已并入 PyMuPDF。见包内 `METADATA`。 |
| pillow | 13.0.0 | PIL 与 Pillow 使用 MIT-CMU。随包 `licenses/LICENSE` 另列 FreeType、libjpeg-turbo、libpng、libwebp、TIFF 等库的声明。 |
| pillow-heif | 1.9.0 | 源码为 BSD-3-Clause。Windows 预编译包包含其他库，详见下文。 |
| opencv-python-headless | 5.0.0.93 | 包装代码为 MIT，OpenCV 本体为 Apache-2.0。随包的 FFmpeg 适用 LGPLv2.1。详见 `LICENSE.txt` 和 `LICENSE-3RD-PARTY.txt`。 |
| numpy | 2.5.4 | NumPy 主体为 BSD-3-Clause，另有 0BSD、MIT、Zlib、CC0-1.0 等。OpenBLAS、LAPACK 和 GCC 运行库等声明见 `licenses/LICENSE.txt` 及子目录。 |
| pyside6-essentials | 6.12.0 | Qt for Python。开源选项为 LGPL-3.0-only、GPL-2.0-only 或 GPL-3.0-only。轻扫动态加载 Qt，按 LGPLv3 路径使用。 |
| shiboken6 | 6.12.0 | Qt for Python 的绑定支持库，开源选项同上。详见 [Qt for Python 许可说明](https://doc.qt.io/qtforpython-6/commercial/index.html)。 |

**PyMuPDF 的许可标记。** 2.0 安装包的 `COPYING`、`METADATA` 和上游发布页均列明 AGPLv3 或商业许可。该版 `pymupdf/__init__.py` 文件头还含有 `GPL-3.0-only` 标记。这里按发行包和权利人公布的 AGPLv3 路径使用，未将该单个文件头解释为对整个库的另行授权。

### HEIC 与 HEIF

轻扫通过 [pillow-heif](qingscan/photos.py) 读取照片。该项目的[预编译包声明](https://github.com/bigcat88/pillow_heif/blob/v1.9.0/LICENSES_bundled.txt)将整个包标为 GPLv2，并列出 libheif 与 libde265（LGPLv3）、x265（GPLv2）以及 Windows 的 MinGW 运行库及其例外条款。应用只读取 HEIC 照片，预编译包仍包含编码器。

[x265 4.3 的编码器源码](https://github.com/Multicorewareinc/x265/blob/4.3/source/encoder/api.cpp#L1-L11)允许选择 GPL 第 2 版或后续版本。对于可按 GPLv3 使用的部分，[GPLv3 第 13 条](https://www.gnu.org/licenses/gpl-3.0.html#section13)与 [AGPLv3 第 13 条](https://www.gnu.org/licenses/agpl-3.0.html#section13)允许组合，组合后各部分仍适用各自许可。该源码声明只说明相关代码的授权范围。若要直接分发完整的预编译包或免安装版，须另行核对整个包的适用版本、所含动态库、版权声明及对应源码的提供方式。

## 文字识别与模型

| 组件 | 版本 | 许可与来源 |
| --- | --- | --- |
| rapidocr | 3.10.0 | Apache-2.0。Copyright © 2021 RapidAI。代码与模型权重有各自的权利人。 |
| onnxruntime | 1.31.0 | MIT。Copyright © Microsoft Corporation。另见 `onnxruntime/ThirdPartyNotices.txt`。 |
| shapely | 2.2.0 | BSD-3-Clause。包含 GEOS（LGPLv2.1）。另见 `licenses/LICENSE_GEOS` 和 `licenses/LICENSE_win32`。 |
| pyclipper | 1.4.0 | Python 包装代码为 MIT，底层 Clipper 库为 Boost Software License 1.0。见随包 `METADATA`。 |
| omegaconf | 2.4.0 | BSD-3-Clause。另见 `licenses/ATTRIBUTION/LICENSE-antlr4`。 |
| pyyaml | 6.0.3 | MIT |
| flatbuffers | 25.12.19 | Apache-2.0。见 `flatbuffers/__init__.py`。 |
| protobuf | 7.36.2 | BSD-3-Clause |

RapidOCR 将来自 PaddleOCR 的模型转换或封装为 ONNX 格式。上游权重的版权归百度及相应 PaddleOCR 权利人所有。以下三个模型按 [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) 提供。

| 用途 | RapidOCR 文件名 | 上游模型 |
| --- | --- | --- |
| 检测文字区域 | `PP-OCRv6_det_small.onnx` | PP-OCRv6_small_det |
| 识别文字 | `PP-OCRv6_rec_small.onnx` | PP-OCRv6_small_rec |
| 判断文字方向 | `ch_ppocr_mobile_v2.0_cls_mobile.onnx` | ch_ppocr_mobile_v2.0_cls |

[轻扫的模型清单](qingscan/models.json)记录文件大小和 SHA-256。模型来源、转换说明、校验值和再分发要求见 [RapidOCR 3.10.0 模型声明](https://github.com/RapidAI/RapidOCR/blob/v3.10.0/python/MODEL_LICENSES.md)。再分发模型时应附上 Apache-2.0 全文，保留适用的署名、版权及 NOTICE 内容，并明确标注所做修改。

## 其他 Python 依赖

| 组件 | 版本 | 许可与声明 |
| --- | --- | --- |
| certifi | 2026.10.19 | MPL-2.0 |
| charset-normalizer | 3.5.2 | MIT |
| colorama | 0.4.6 | BSD-3-Clause |
| colorlog | 6.12.0 | MIT |
| idna | 3.20 | BSD-3-Clause |
| networkx | 3.7 | BSD-3-Clause |
| packaging | 26.3 | Apache-2.0 或 BSD-2-Clause |
| psutil | 7.2.2 | BSD-3-Clause |
| requests | 2.34.2 | Apache-2.0。随包 NOTICE 为 Requests，Copyright 2019 Kenneth Reitz。 |
| six | 1.17.0 | MIT |
| tabulate | 0.10.0 | MIT |
| tqdm | 4.70.1 | MPL-2.0 和 MIT，按贡献适用。详见 `licenses/LICENCE`。 |
| urllib3 | 2.8.0 | MIT |

## 查阅原文与再分发

- [CPython 3.14.3](https://www.nuget.org/packages/python/3.14.3) 的许可及历史声明见安装后的 `.runtime/tools/LICENSE.txt`。随附的 pip 25.3 采用 MIT 许可，内置组件另有各自条款。
- 在 `.runtime/tools/Lib/site-packages/` 下查找对应的 `包名-版本.dist-info` 目录，包名中的短横线通常写成下划线。可在该目录、其 `licenses` 子目录或模块目录中查阅原文。例如，HEIC 二进制包的说明位于 `pillow_heif-1.9.0.dist-info/licenses/LICENSES_bundled.txt`。
- 如将运行环境、动态库或模型一并打包，请按实际交付内容保留相应的许可全文、版权和免责条款、第三方声明及必要的修改说明，履行对应的源码提供义务。对 LGPL 组件还需保留用户替换或重新链接相应库的能力。本文用于查找和理解这些条款，完整条件以上游许可原文为准。

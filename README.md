# 截图翻译工具 Screenshot Translator

按《截图翻译工具模块设计文档（v2.0 修订版）》实现的轻量截图翻译工具：提交任意截图 → 识别文字 → 质量门判定 → 翻译为指定目标语种 → 对照 / 覆盖视图展示。

- 维护者：[zhaiyongxiang](https://github.com/zhaiyongxiang)
- 设计依据：`docs/截图翻译工具模块设计文档_v2.0.docx`（v2.0 修订版，落实评审报告 4 个 P0、6 个 P1、3 个 P2 共 13 项）
- 评审依据：`docs/设计评审报告_截图翻译工具.md`
- 版本：2.0.0 ｜ 依赖：Python 3.10+ 与 Pillow（其余全部标准库）

## 一、快速开始

```bash
# 1) 安装唯一第三方依赖
python -m pip install -r requirements.txt

# 2) 跑测试（标准库 unittest，117 项）
python -m unittest discover -s tests -t .

# 3) 命令行跑一张图（用示例截图 + 示例 OCR 结果，离线可运行）
python -m screenshot_translator examples/sample_screenshot.png --target zh --ocr-json examples/sample_ocr.json

# 3b) 截图按键：直接弹全屏框选，截取任意区域后识别翻译（仅 Windows 桌面）
python -m screenshot_translator --shot --target zh --ocr-json examples/sample_ocr.json

# 4) 启动本地 Web 演示（截图按键 / 粘贴 / 拖入 / 选文件、对照 / 覆盖视图、重试、改字、导出）
python -m screenshot_translator.webui --port 8765
#   浏览器打开 http://127.0.0.1:8765
```

示例截图与 OCR 结果在 `examples/` 下，可直接用于验证整条链路。不传 `--ocr-json` / `--ocr-cmd` 时识别结果为空，会按设计走「无文字」路径提示换图。

**截图按键怎么用**：Web 演示左栏点「📷 截图翻译」（或 CLI 的 `--shot`）→ 屏幕被冻结并铺满全屏选区窗 → 按住鼠标左键拖拽框选要翻译的区域 → 松开即自动提交，走与粘贴 / 拖入 / 选择文件完全相同的链路。`Esc` / 右键 / 单击（未拖拽）取消，不提交任何内容。截到的区域先作为一张新截图过输入校验（≤10MB、≤4000×4000，超限等比缩放），再识别 → 敏感扫描 → 质量门 → 翻译 → 展示。

## 二、模块与设计的对应关系

主链路五模块 + 横切四模块，一个模块一个文件，职责边界与设计书表 2 一致：

| 设计书模块 | 代码文件 | 职责（一句话） | 明确不做 |
|---|---|---|---|
| 接入与交互层 | `screenshot_translator/access.py` | 输入校验清单、目标语言读取、任务序号与取消/幂等 | 不解析图像内容，不做敏感判定 |
| 图像预处理与质量门 | `preprocess.py`（归一化）、`quality_gate.py`（阈值判定 + 待确认状态机） | 预处理只归一化；质量门在识别之后按阈值分流 continue / confirm / invalid | 识别前不做模糊类判定（ADR-005） |
| 文本识别与版面分析 | `recognition.py` | 输出 11 字段文本块序列：块ID/母块ID/块类型/坐标/原文/行结构/语种/置信度/阅读序/敏感标记/切分段数 | 不翻译、不判敏感（敏感标记由隐私模块回填） |
| 翻译编排 | `orchestrator.py` | 语种路由、长块按母块切分、批处理、逐块容错重试、母块按段序拼装 | 不关心像素位置，不拼装界面 |
| 结果组装与展示 | `presentation.py` | 按块 ID 对齐原文/译文/位置/阅读序，占位规范、对照/覆盖视图、复制/导出、改字入口 | 不发起翻译，不改写识别结果 |
| 语言配置管理 | `language_config.py` | 目标语种清单、默认值（zh 界面 → en） | 不判断截图语种 |
| 隐私边界 | `privacy.py` | 敏感内容扫描打标、外发字段白名单、改字重扫 | 不在识别前做内容判定 |
| 错误与降级 | `error_policy.py` | 错误总表（话术 ↔ 事件）、重试阈值、5 分钟滚动失败率、降级判定、指标 | 不替业务模块做业务判断 |
| 会话与缓存 | `session_cache.py` | 缓存键（图哈希 + 源语种对 + 目标语种 + 版本号）、会话内复用、留存需确认 | 不跨用户共享、不绕过隐私留存 |
| （集成） | `pipeline.py` | 按图 2 主流程串起各模块，持有会话状态、暴露 submit/confirm/cancel/retry/edit | 只编排，不重写业务规则 |
| （入口） | `cli.py` / `__main__.py` / `webui.py` + `webui_static.html` / `screencapture.py` | 命令行、本地演示界面与截图按键 | 界面层不重写业务规则 |

## 三、已落实的设计要点（可逐项核对）

**P0-1 隐私边界 = 分跳清单 + 字段白名单**
- 接入层只提示风险并取用户确认（`privacy_ack`），不做内容级判定；未确认不分配任务序号、不进链路（`submit(..., privacy_ack=False)` → `privacy_pending`）。
- 内容级敏感扫描只在识别完成后、外发前做：`PrivacyBoundary.scan_blocks`，命中即标 `sensitive` 并阻断该块外发（母块/子块敏感标记双向传播）。
- 外发载荷白名单只有三个字段 `text / lang / block_id`（`build_outbound_payload`），整图、坐标、置信度、阅读序、行结构、块类型、敏感标记一律不发。
- 用户改字/遮蔽后重扫，不再命中则放行；再次命中重新阻断。
- 默认不留存；开启留存需显式确认并记日志事件（`enable_retention(confirm=True)`）。

**P0-2 文本块契约 + 母块/子块拼装**
- 块序列 11 字段冻结在 `models.TextBlock`；块 ID `b-001`… 识别阶段生成后不可变。
- 长块超过 `max_block_chars`（默认 2000）按母块切分，子块 ID = 母块 ID + 段序号（`b-001#2`），切分段数写入契约。
- 编排只对子块发起翻译；展示按段序拼装；任一段缺失 → 母块判 `partial`、整块原文占位、已得片段折叠在占位内可展开；母块缺段时不会被误显示为成功。

**P0-3 译文状态 + 重试阈值 + 降级**
- 状态四值 `success / skipped / failed / partial` + 失败原因五类 `timeout / rate_limit / unavailable / rejected / too_long` + `retryable`。
- 自动重试：单块上限 3 次；同块连续 2 次失败提前降级（先于上限生效）；`rejected / too_long` 不重试。
- 整图全块失败或识别为空 → `original_only` 仅原文降级态；全部块被跳过（目标语种/敏感/水印）不算降级。
- 外部翻译能力 5 分钟滚动失败率 > 30% → 健康状态 `degrading=True`，窗口滚出后自动解除。
- 重试计数按"一次翻译调用"隔离，块 ID 在任务间复用不会串用计数。

**P0-4 质量门阈值口径 + 待确认状态机**
- 均值口径：整图非水印母块置信度算术平均。`≥T1`(0.85) 直接 continue；`T2 ≤ 均值 < T1`（0.60）confirm；`<T2` invalid。阈值走 `AppConfig` 可配（`--set quality_t1=0.9`）。
- confirm 时停在 `pending_confirm`：识别结果先展示、**不启动编排**；用户 `continue / retake / cancel` 三选一；60 秒无操作按取消处理（`confirm(..., now=created_at+60)` → `cancelled`），不默认放行。
- 低置信度块（单块 `< T2`）标 `[需复核]` 仍进编排，可手动改字后重翻；改字沿用原块 ID，改完清"需复核"标记并触发该块重译。

**P1-1 输入校验清单（接入层唯一入口）**：格式白名单 PNG/JPG/WebP/BMP；按内容嗅探拒绝 SVG/XML；动图未声明取首帧则拒绝（声明后取首帧）；单图 ≤10MB；像素 >4000×4000 等比缩放、缩后仍超拒绝；超 4 倍硬上限（解压炸弹）直接拒绝；文件名不参与路径拼接。

**P1-2 缓存**：键 = 图片内容哈希 + 源语种对 + 目标语种 + 版本号；默认只在会话内存，写盘须显式确认；换图/换语种/换版本必然重新请求；`clear_cache()` 同步清识别结果、译文、术语表与会话状态。

**P1-3 可观测**：七阶段（access / preprocess / recognition / privacy / quality_gate / orchestration / presentation）打点耗时、成功/失败计数、失败原因分桶、敏感拦截次数与类型（不记正文）；错误码 ↔ 用户话术 ↔ 事件一一对应（`ERROR_CATALOG`）；健康状态位 `health()`。

**P1-4 操作语义**：任务序号单调递增，只接受最新序号；旧序号操作返回 `superseded` 并记 `task_superseded`；取消不回填（翻译中途取消，结果不写入状态、不展示）；重试/改字按"任务序号 + 块 ID"幂等去重（进行中同键忽略）。

**P1-6 上下文衔接**：`context_window` = 父块标题（若为标题）+ 同块相邻 1 段，只带文本、≤500 字符；轻量术语表首次出现建立、同图内生效、不跨会话、上限 200 条；同母块各段允许并发/乱序返回，按段序拼装。

**P2-1 占位规范（表 5）**

| 块状态 | 占位呈现 | 复制 | 导出（对照文档 / 纯译文） |
|---|---|---|---|
| 成功 | 无占位 | 译文 | 译文 / 译文 |
| 失败 | 原文 + `[原文·未翻译]`，留在阅读序原位 | 只复制原文 | 原文 + 标签 / 只原文 |
| 跳过（已是目标语种） | 原文 + `[跳过·已是目标语种]` | 只复制原文 | 原文 + 标签 / 只原文 |
| 低置信度 · 需复核 | 原文 + `[需复核]`，提供改字入口 | 当前原文 | 保留 `[需复核]` 标签 |
| 部分成功（母块缺段） | 整块原文 + `[原文·未翻译]`，已得片段折叠可展开 | 不提供"复制整块"（返回空） | 按失败态处理，附已得片段 |
| 敏感阻断（P0-1 补充） | 原文 + `[敏感·未外发]` | 只复制原文 | 原文 + 标签 / 只原文 |
| 本地处理模式（补充） | 原文 + `[本地处理·未翻译]` | 只复制原文 | 原文 + 标签 / 只原文 |

> 后两行是按 P0-1 分跳清单与"本地处理"开关在实现中补充的占位，语义与失败/跳过行一致（不隐藏、不跳位、只复制原文），不改动表 5 原有四行。

**P2-3 范围红线**：首版只做单图主链路 + 四个横切规则的最小实现；批量、术语表外部库、导出文档渲染、语音、插件嵌入未进入首版验收。

## 四、接入真实 OCR 与翻译

依赖倒置，两个接口都可注入：

**1）OCR：`Recognizer.recognize(img) -> List[dict]`**，原始块字段 `bbox / text / lines / lang / confidence / block_type`。

- 已有 JSON 识别结果：`--ocr-json blocks.json`（结构见 `examples/sample_ocr.json`）。
- 任意外部 OCR 命令：`--ocr-cmd "tesseract {image} stdout -l eng --psm 6 tsv"`（命令必须含 `{image}` 占位符，向 stdout 输出 JSON 块数组；非零退出按无文字处理）。也可写自己的包装脚本，把 tesseract TSV / PaddleOCR 结果转成上述 JSON 即可。
- 代码内注入：`TranslationEngine(recognizer=MyRecognizer())`。

**2）翻译：`TranslationProvider.translate(items, target_lang) -> {block_id: text}`**，`items` 就是白名单载荷（只有 `text / lang / block_id`）。

- 默认 `EchoProvider` 为离线演示（返回 `[zh] 原文`），不联网。
- 接入真实翻译能力时实现该接口并在构造时注入；抛 `TranslationError(FailReason.TIMEOUT / RATE_LIMIT / SERVICE_UNAVAILABLE / CONTENT_REJECTED / BLOCK_TOO_LONG)` 即走编排的重试/降级规则：

```python
from screenshot_translator.pipeline import TranslationEngine
from screenshot_translator.orchestrator import TranslationError
from screenshot_translator.models import FailReason

class MyProvider:
    def translate(self, items, target_lang):
        # items 仅含 text / lang / block_id；调用外部翻译后按 block_id 返回
        ...

engine = TranslationEngine(provider=MyProvider(), recognizer=MyRecognizer())
result = engine.submit(open("shot.png", "rb").read(), target_lang="zh")
print(result.model["items"][0]["translated"])
```

## 五、命令行用法

```
python -m screenshot_translator [IMAGE] [选项]
  --shot                   截图按键：弹全屏框选，截取任意区域当作截图提交（仅 Windows 桌面，可省 IMAGE）
  --target, -t CODE        目标语种（默认按界面语种：zh→en）
  --ocr-json FILE          离线 OCR 结果 JSON
  --ocr-cmd  CMD           外部 OCR 命令模板（含 {image}）
  --view compare|overlay   展示视图（默认 compare）
  --mode bilingual_doc|plain_translation   导出模式
  --confirm continue|retake|cancel         质量门"需确认"时的选择；不传则停在待确认
  --local-only             本地处理：不对外发送，仅保留原文
  --no-privacy-ack         不确认隐私提示（应被拒绝进入链路）
  --allow-first-frame      动图显式声明取静态首帧
  --out FILE               导出文本写入文件
  --json                   输出完整结构化结果
  --set KEY=VALUE          覆盖阈值配置，如 --set quality_t1=0.9
```

退出码：`0` 完成；`1` 被拒绝 / 无文字 / 无效 / 取消 / 过期；`2` 停在待确认。

`--shot` 截到的区域与文件提交走同一条链路：先过输入校验清单（≤10MB、≤4000×4000，超限等比缩放，缩后仍超则拒绝），再识别 → 敏感扫描 → 质量门 → 翻译编排 → 展示。截图本身不引入任何绕开隐私边界或输入校验的旁路。

## 六、目录结构

```
screenshot-translator/
├─ screenshot_translator/
│  ├─ config.py           阈值与策略（口径写死、数值可配，附录 B 默认值）
│  ├─ models.py           数据契约（表 3）：TextBlock / TranslationResult / DisplayItem / StageMetrics
│  ├─ access.py           接入层：输入校验清单、任务序号、取消、幂等
│  ├─ preprocess.py       预处理：归一化（EXIF 方向、RGBA→RGB、兜底缩放）
│  ├─ recognition.py      识别与版面：块 ID、阅读序、块类型、长块切分、resplit_text
│  ├─ privacy.py          隐私边界：敏感扫描、白名单、改字重扫
│  ├─ quality_gate.py     质量门：均值阈值、待确认状态机与超时
│  ├─ orchestrator.py     编排：路由、上下文窗口、术语表、重试、母块拼装
│  ├─ presentation.py     展示：占位、视图、定位、复制、导出、改字
│  ├─ language_config.py  语言配置：目标清单、默认值
│  ├─ error_policy.py     错误与降级：错误总表、重试阈值、降级判定、指标
│  ├─ session_cache.py    会话与缓存：缓存键、留存确认、清除
│  ├─ pipeline.py         集成引擎：submit/confirm/cancel/retry/edit/export
│  ├─ cli.py / __main__.py  命令行入口
│  ├─ screencapture.py    截图按键：全屏冻结 + 框选窗口 → PNG 字节（纯 ctypes + Pillow）
│  └─ webui.py + webui_static.html  本地演示服务与界面
├─ tests/                 标准库 unittest，117 项
├─ examples/              示例截图与 OCR JSON
├─ docs/                  设计文档 v2.0、设计评审报告
├─ requirements.txt
└─ README.md
```

## 七、测试覆盖

`python -m unittest discover -s tests -t .` → 117 项全部通过，按模块对应设计条目：

| 测试文件 | 数量 | 覆盖的设计要求 |
|---|---|---|
| `test_access.py` | 15 | P1-1 输入校验（空/超体积/SVG 嗅探/非图片/格式/动图声明/像素炸弹/缩放）；P1-4 序号/取消/幂等 |
| `test_privacy.py` | 6 | P0-1 白名单三字段、允许清单语义、四类敏感命中、母子块传播、改字重扫、接入提示、规则可配 |
| `test_recognition.py` | 9 | P0-2 11 字段契约、块 ID、多栏阅读序、水印不排名、空结果、长块切分与子块 ID、改字重切分 |
| `test_quality_gate.py` | 11 | P0-4 T1/T2 边界、空文本、水印不计均值、子块不重复计、阈值可配、三选一、60 秒超时按取消 |
| `test_orchestrator.py` | 19 | P0-2 母块拼装/缺段、乱序返回、P0-3 重试次数/两类不可重试/降级、P1-6 上下文/术语表、白名单外发、全部跳过不降级 |
| `test_presentation.py` | 11 | P2-1 占位规范、母块折叠、段序拼装、视图切换保定位、复制规则、导出两模式、改字沿用 ID |
| `test_cache.py` | 4 | P1-2 缓存键四要素、默认不写盘、留存需确认、清除同步 |
| `test_pipeline.py` | 25 | 图 2 全链路、待确认不编排/超时取消/重取/取消、低置信改字重译、长文本切分、隐私确认、仅原文降级、重试全部、任务过期、取消不回填、缓存命中、本地处理、总长截断、导出 |
| `test_screencapture.py` | 17 | 截图按键：选区归一化（方向/裁剪/误触）、冻结图裁剪映射、`/api/capture` 三分支（取消/不可用/成功提交）、隐私确认、本地处理、CLI `--shot` 参数 |

## 八、待确认事项（附录 B 的默认值已落在 `config.Thresholds`，拍板后只改数值不改契约）

| 编号 | 事项 | 当前默认值 |
|---|---|---|
| B-1 | 质量门 T1 / T2 | 0.85 / 0.60 |
| B-2 | 输入上限 | ≤10MB、≤4000×4000（超限等比缩放，缩后仍超拒绝） |
| B-3 | 重试与降级 | 自动重试上限 3 次；连续 2 次失败提前降级；5 分钟滚动失败率 >30% 置"降级中" |
| B-4 | 外发字段白名单 | 原文文本、语种、块 ID（当前实现即此三项） |
| B-5 | 覆盖视图长译文溢出 | 单块内折叠展示、不强行缩字（界面气泡 CSS 截断 3 行） |

## 九、已知边界

- 默认 `DefaultRecognizer` 不接 OCR：不传 OCR 结果时按设计走「无文字」路径；"任意截图"的能力取决于注入的 OCR 实现。
- `CommandRecognizer` 假设外部 OCR 能输出设计字段结构的 JSON；现实 OCR 引擎要多一步字段转换脚本，这属于实现适配，不改变模块边界。
- 演示界面是单会话单用户的本机服务（127.0.0.1），不提供登录与多用户隔离；云端部署与跨用户缓存按设计明确不在首版范围（P1-2 / C8）。
- 截图按键（`screencapture.py`）依赖 Windows 桌面会话：用 Pillow 抓屏 + Win32 全屏框选窗，走 DPI 感知的物理像素坐标，支持多显示器跨屏拖选；无桌面会话 / 非 Windows 平台返回「不支持」并提示改用粘贴、拖入或选择文件。截到的区域是冻结画面（窗口已绘制完成），不会把选区框截进去。
- 截图按键截到的图仍是「图像输入」，识别能力仍取决于注入的 OCR 实现（见上一条边界）。
- 轻量术语表只做同会话内候选抽取（`Glossary.learn` 的示意规则），未接入外部术语库（P2 扩展点）。

## 十、截图按键（框选截图）实现说明

从「提交截图」的入口延伸到「采集截图」：界面左栏「📷 截图翻译」按钮 → 服务端 `POST /api/capture` → `screencapture.capture_interactive()`。

1. **冻结整屏**：`ImageGrab.grab(all_screens=True)` 先整屏（虚拟屏，含所有显示器）抓一张图，随后框选窗只画这张冻结图，所以选区框 / 桌面窗口不会把自己截进去；不透明全屏窗保证不会截到「框选窗 dump」。
2. **框选窗口**：Win32 `CreateWindowExW` 无边框置顶全屏窗（`WS_POPUP`，类名 `ScreenshotTranslatorRegionOverlay`，无依赖，不依赖 tkinter）；`WM_LBUTTONDOWN / MOUSEMOVE / LBUTTONUP` 画拖拽框（白底 + 品牌蓝双线，亮暗背景都清晰）；`Esc` / 右键 / 单击（未拖拽，选区小于 3px）取消；超过 `timeout`（默认 120 秒）也按取消处理。
3. **坐标一致**：进程先声明 Per-Monitor DPI 感知（`SetProcessDpiAwareness(2)`）；鼠标坐标、虚拟屏矩形、抓屏像素都在物理像素口径；若冻结图与虚拟屏分辨率仍不一致，`crop_region` 按比例映射。
4. **产出与提交**：选区裁剪为 PNG（与粘贴 / 拖入 / 选择文件同格式），作为一次新的 `submit()` 交给 `TranslationEngine`：同一套输入校验（≤10MB、≤4000×4000）、敏感扫描、质量门、编排、展示；`/api/capture` 返回新任务的 `PipelineResult + snapshot + capture`（含选区尺寸与 base64 图，供覆盖视图气泡定位）。
5. **失败与取消**：取消 → `capture_cancelled`，不分配任务序号、不改会话状态；非 Windows / 无桌面 → `capture_unavailable`，提示改用其他三个入口。
6. **隐私边界不放宽**：截图只是换了一种「拿到图」的方式；截图内容照样过「识别后、外发前」的敏感扫描与字段白名单，未勾选风险确认时仍返回 `privacy_pending`（不分配序号、不进链路）。
7. **命令行也支持**：`python -m screenshot_translator --shot --target zh [--ocr-json ...]`；`--shot` 时 IMAGE 可省略，缺 IMAGE 且无 `--shot` 仍按用法错误退出（退出码 2）。
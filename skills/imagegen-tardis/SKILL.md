---
name: imagegen-tardis
description: 通过 Tardis 的 OpenAI 兼容接口生成或编辑位图，默认使用 gpt-image-2.6-sunburst，支持用 gpt-image-2.6-flare 快速试稿，并在 Codex 聊天中预览和交付图片。适用于用户指定使用 Tardis 生图通道的请求。
---

# Tardis 生图

使用本目录的 `scripts/image_gen.py` 调用 `https://sub-tardis.ai-you.top/`。脚本将该站点的 `/v1` 作为默认 OpenAI 兼容 API 路径；如供应商提供不同路径，可用 `--base-url` 指定完整 API Base URL。真实请求会产生供应商费用。

## 模型与试稿选择

| 用户意图 | 使用模型 | 脚本参数 |
| --- | --- | --- |
| 未指定模式、正式出图、最终交付 | `gpt-image-2.6-sunburst`（默认） | 不传模型参数 |
| 快速试稿、先看效果、探索构图或风格 | `gpt-image-2.6-flare` | `--draft` |
| 明确指定模型 | 用户指定的模型 | `--model <模型名>` |

- 生成和编辑均遵循同一选择规则。用户明确指定模型时优先遵循，`--model` 与 `--draft` 互斥；不要根据“快一点”等偏好覆盖其指定模型。
- 未表达试稿意图时直接用默认模型，不必每次追问。需要补充用途或风格时，可顺带提供“默认正式出图 / 快速试稿”选择；已有选择直接沿用，用户要求“转正式图 / 出最终版”时切回 Sunburst，明确指定的其他模型除外。
- 快速试稿用于确认方向，不自动降低尺寸、质量或修改用户指定的数量；未指定数量时默认 1 张，不额外生成正式版或模型对比图。
- 试稿后交付预览并注明“试稿”和实际模型。用户要求制作正式图后，用 Sunburst 生成或编辑；需要延续布局或主体时，将选中的试稿作为 `edit --image` 输入，并保留已确认的提示词、画幅、文字和约束，保存为新文件。
- 模型不可用或参数不兼容时说明实际错误，不静默换模型、删减约束或重发付费请求。不根据“试稿”名称承诺更低价格或固定速度。

## 密钥配置

脚本默认从当前用户主目录动态解析凭据路径：

```text
Path.home() / ".tardis-skill" / "imagegen-tardis" / "credentials.json"
```

首次使用或凭据无效时，先停止真实请求并向用户说明当前环境缺少 Tardis API Key。让用户在随后出现的隐藏输入提示中输入密钥，再运行下面的配置命令。不要让用户把密钥放进普通聊天消息、命令行参数、提示词或共享文档：

```powershell
python .\skills\imagegen-tardis\scripts\image_gen.py configure
```

配置命令会自动创建目录、原子写入凭据并避免在输出中显示密钥。配置完成后，重新执行原来的 `--preflight --dry-run`，确认凭据可读，再继续真实请求。凭据默认保存到 `Path.home() / ".tardis-skill" / "imagegen-tardis" / "credentials.json"`，下次调用会直接读取。需要测试或手动迁移时，可显式传入 `--credential-file`；`--auth-file` 和 `--config-file` 仅作为显式兼容参数，不会自动回退读取。

## 真实请求的网络执行规则

真实生图请求直接访问外部 Tardis API。第一次正式请求前，先用 `--preflight --dry-run` 完成本地参数、输入文件、输出路径和凭据检查。发现 `CREDENTIAL_REQUIRED` 时，向用户请求通过隐藏输入配置密钥，保存成功后重新执行预检。预检通过后，再在 Codex 中使用允许外部网络访问的命令执行环境发起真实请求。不要先在受限沙箱内发起一笔正式请求，再根据失败结果重发。

如果当前环境无法提供外部网络访问，应停止真实生图并把项目中的图片状态记录为 `pending`。文档、JSON、Markdown 和 HTML 可以继续生成，但不能把待生成图片标记为成功。

脚本会关闭 OpenAI SDK 的自动重试，避免连接状态不明确时重复提交付费请求。连接异常且没有 HTTP 状态码时，状态文件记录为 `unknown`，这表示需要人工判断是否重试。收到明确的 HTTP 4xx 或 5xx 响应时记录为 `failed`，不能因为错误类型相似而自动重发。

## 生成与编辑

1. 明确用途、主体、风格、画幅、数量、画面文字和必须保留的内容。原需求详细时只整理表达；笼统时可补足合理的构图细节，不添加未经要求的品牌、人物或文案。
2. 提示词按“用途 → 主体与场景 → 关键细节 → 构图与光线 → 必须出现的文字 → 保留或避免项”组织，按需要选用，不机械填满。编辑时写明“只改什么、保持什么不变”；多张输入图要在提示词中逐一编号和说明角色。
3. 先执行本地预检：

```powershell
python .\skills\imagegen-tardis\scripts\image_gen.py generate --prompt '本地预检' --out .\outputs\image.png --preflight --dry-run
```

如果输出 `CREDENTIAL_REQUIRED`，先向用户请求通过隐藏输入配置密钥，完成后重新执行这条预检命令。预检只读取本地凭据，不访问供应商，也不产生费用。

4. 通过外部网络执行环境调用 `generate` 生成新图，调用 `edit` 修改现有图。默认生成 PNG。用户指定尺寸、质量、输出格式或保存位置时，传入对应参数；不要假定其他模型支持相同参数。
5. 批量任务为每项使用稳定的 `--request-id`，并共享一个 `--status-file`。已成功的输出可以使用 `--resume` 跳过，失败或状态未知的项目单独处理，不重复执行整批任务。

示例：

```powershell
python .\skills\imagegen-tardis\scripts\image_gen.py generate `
  --prompt '哑光陶瓷咖啡杯，真实产品摄影，柔和摄影棚光，无商标和文字' `
  --out .\outputs\cup.png `
  --request-id inventory:cup:reference:v1 `
  --status-file .\outputs\imagegen-status.json

python .\skills\imagegen-tardis\scripts\image_gen.py generate `
  --prompt '先确认构图与光线的横幅产品照片，无文字' `
  --draft --size 1536x1024 `
  --out .\outputs\banner-draft.png

python .\skills\imagegen-tardis\scripts\image_gen.py generate `
  --prompt '延续已确认布局的正式横幅产品照片，无文字' `
  --out .\outputs\banner-final.png `
  --resume --status-file .\outputs\imagegen-status.json `
  --request-id inventory:banner:final:v1

python .\skills\imagegen-tardis\scripts\image_gen.py edit `
  --image .\outputs\banner-draft.png `
  --prompt '保留构图、主体与光线，完善产品材质和边缘细节，无文字' `
  --out .\outputs\banner-final.png
```

可用 `--prompt-file` 传入 UTF-8 文本文件。`--n` 生成同一提示词的多个变体；不同素材分别调用。`--resume` 会验证已有输出的图片格式，只跳过有效文件。单独使用 `--dry-run` 不读取密钥；与 `--preflight` 一起使用时会检查凭据，但仍不调用接口。运行 `python scripts/image_gen.py --help` 查看完整参数。

## 状态文件

传入 `--status-file` 后，脚本以原子写入方式维护一个 JSON 文件。状态记录包含请求 ID、模型、命令、输出路径、更新时间和脱敏错误信息，不保存 API Key 或完整提示词。

状态值含义如下：

| 状态 | 含义 |
| --- | --- |
| `running` | 已完成本地检查，正在提交真实请求 |
| `succeeded` | 输出文件已保存并通过格式检查 |
| `failed` | 已收到明确错误或本地校验失败 |
| `unknown` | 网络连接或超时导致请求提交状态无法确认，需要人工判断是否重试 |

## Codex 交付

生成或编辑完成后，在**最终聊天回复**中直接嵌入每张交付图片，使用户在 Codex 聊天框内看到预览：

```markdown
![图片预览](C:/absolute/path/to/output.png)
[下载原图](C:/absolute/path/to/output.png)
```

把示例路径替换为脚本输出的**绝对路径**；脚本已将 Windows 路径转换为 Markdown 友好的正斜杠形式。路径含空格时用 `<...>` 包住链接目标。不要只给文件名、相对路径或 Markdown 代码块，也不要只调用 `view_image` 而省略最终回复中的图片。多张图逐张嵌入并提供各自的文件链接；如果图片无法在聊天中渲染，仍给出可访问的绝对文件链接。简要注明试稿或正式出图、实际模型和保存位置。
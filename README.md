# Echo360 Online Subtitle Translator

[简体中文](README.md) · [English](README.en.md)

在 Echo360 录播课中同步查看原文和译文。扩展会分批翻译课程已有的字幕或文字稿，第一批译文完成后就能边看边读。

[安装与使用](#安装与使用) · [常见问题](#常见问题) · [技术](#技术) · [贡献指南](#贡献指南) · [致谢](#致谢) · [隐私政策](PRIVACY.md)

## 安装与使用

1. [下载源码 ZIP](https://github.com/bryanxianyu/echo360-online-subtitle-translator/archive/refs/heads/main.zip) 并解压，或克隆本仓库。
2. 在 Chrome 打开 `chrome://extensions/`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择仓库中的 `extension/` 文件夹。
3. 点击浏览器工具栏中的扩展图标，选择翻译服务。使用 **Google Translate** 可免填 API Key。使用 DeepSeek、Gemini、OpenAI 或 DeepL 时，填入对应的 API Key，点击「点此验证服务」。
4. 打开或刷新 Echo360 录播页，点击右下角的悬浮球展开面板。点击齿轮选择目标语言（默认简体中文），再点击 **加载翻译字幕**。

> 加载翻译字幕时，扩展会将原文发送给所选翻译服务。API Key、偏好设置和字幕缓存保存在本机。详见[隐私政策](PRIVACY.md)。

## 常见问题

**课程没有 CC 按钮，还能翻译吗？**

如果课程提供可访问的文字稿（Transcript），扩展也会尝试读取。课程需要至少有一种可用的文本来源，扩展不支持从音频生成字幕。

**切换双语显示需要重新翻译吗？**

在面板的齿轮菜单中切换双语显示、调整原文和译文顺序或更改字号即可。点击「重新翻译」会清除当前字幕缓存并再次请求翻译服务。

**倍速播放时漏字幕怎么办？**

如果启用了「使用原生字幕注入（Beta）」，请关闭它，切回默认字幕覆盖层。Safari 原生全屏和画中画模式下，字幕显示取决于浏览器支持。

## 技术

扩展采用 Manifest V3 和原生 JavaScript。内容脚本从 Echo360 播放器或文字稿接口读取字幕，后台 Service Worker 分批请求翻译服务。每批译文返回后，页面按 WebVTT 时间戳更新字幕。

## 贡献指南

反馈问题时，请在 [Issues](https://github.com/bryanxianyu/echo360-online-subtitle-translator/issues) 中附上浏览器版本、翻译服务、复现步骤和预期结果。请隐去 API Key 和课程私密信息。

提交 Pull Request 前，请运行下方测试和构建命令。修改字幕显示时，请附上正常播放和全屏模式下的截图，方便复核。

### 开发与构建

在仓库根目录使用 Node.js 和 npm 运行以下命令。

```bash
npm ci
npm test
npm run build
```

| 构建命令 | 扩展目录 | 本地后端 |
| --- | --- | --- |
| `npm run build:store` | `dist/extension-store/` | 移除入口和本地访问权限 |
| `npm run build:dev` | `dist/extension-dev/` | 保留调试入口和本地访问权限 |

`npm run build` 同时生成两个版本及对应的 ZIP 文件。发布到 Chrome 网上应用店时使用 `dist/echo360-online-subtitle-translator-store.zip`。

<details>
<summary>启动可选的本地 FastAPI 后端</summary>

扩展默认直连翻译服务。调试本地翻译时，在 Python 虚拟环境中从仓库根目录运行以下命令，然后在开发版设置中启用本地后端。

```powershell
cd backend
python -m pip install -r requirements.txt
# 将扩展 ID 替换为 chrome://extensions/ 中开发版的实际 ID
$env:ECHO360_ALLOWED_ORIGINS = "chrome-extension://扩展ID"
python -m uvicorn app:app --host 127.0.0.1 --port 8765 --reload
```

以上命令使用 PowerShell。macOS 和 Linux 请用 `export ECHO360_ALLOWED_ORIGINS="chrome-extension://扩展ID"` 设置来源。额外的开发页面来源可用英文逗号分隔，需包含协议和实际端口。

内置翻译脚本会将成功批次保存在本机 `backend/.cache/`。刷新网页或重启后端后，使用相同字幕和翻译设置点击「加载翻译字幕」即可续译。点击「重新翻译」会清除该任务的进度并从头开始。中断时尚未保存结果的请求可能重复计费。

访问 [健康检查](http://127.0.0.1:8765/health) 确认服务已启动。

</details>

## 致谢

感谢 [Noto CJK](https://github.com/notofonts/noto-cjk) 项目提供扩展内置的简体中文字幕字体。

[字幕渲染说明](docs/subtitle-rendering.md) · [商店发布说明](CHROME_STORE.md) · [GPL-3.0 许可证](LICENSE)

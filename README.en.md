# Echo360 Online Subtitle Translator

[简体中文](README.md) · [English](README.en.md)

Watch Echo360 recordings with the original captions and translations side by side. The extension translates existing captions or transcripts in batches, so you can start watching as soon as the first batch is ready.

[Getting started](#getting-started) · [FAQ](#faq) · [Technology](#technology) · [Contributing](#contributing) · [Acknowledgments](#acknowledgments) · [Privacy policy](PRIVACY.md)

## Getting started

1. [Download and extract the source ZIP](https://github.com/bryanxianyu/echo360-online-subtitle-translator/archive/refs/heads/main.zip) or clone this repository.
2. Open `chrome://extensions/` in Chrome, enable **Developer mode**, click **Load unpacked**, and select the repository’s `extension/` folder.
3. Click the extension icon in the toolbar and choose a translation service. **Google Translate** works without an API key. For DeepSeek, Gemini, OpenAI, or DeepL, enter your API key and click **点此验证服务** (Verify service).
4. Open or refresh an Echo360 recording and click the floating button in the lower-right corner. Use the gear menu to choose a target language (default is Simplified Chinese), then click **加载翻译字幕** (Load translated subtitles).

> When you load translated subtitles, the extension sends the source text to your selected provider. It stores API keys, preferences, and cached subtitles locally. See the [privacy policy](PRIVACY.md).

## FAQ

**Can I translate a recording without a CC button?**

Yes, if the recording has an accessible transcript. The extension needs captions or a transcript and cannot transcribe audio.

**Do I need to translate again to switch to bilingual subtitles?**

Use the gear menu to toggle bilingual subtitles, swap the text order, or change the font size. Clicking **重新翻译** (Translate again) clears the current subtitle cache and sends a new translation request.

**Why do some subtitles disappear at higher playback speeds?**

If **使用原生字幕注入（Beta）** (Native caption injection) is enabled, turn it off to restore the default overlay. In Safari’s native fullscreen mode and in picture-in-picture, caption support depends on the browser.

## Technology

The extension uses Manifest V3 and vanilla JavaScript. Content scripts read captions from the Echo360 player or transcript API. A background service worker requests translations in batches, and the page uses WebVTT timestamps to display each batch as it arrives.

## Contributing

When [reporting an issue](https://github.com/bryanxianyu/echo360-online-subtitle-translator/issues), include your browser version, translation provider, steps to reproduce, and expected result. Redact API keys and private course information.

Run the tests and build commands below before opening a pull request. For changes to subtitle appearance, include screenshots of both regular and fullscreen playback.

### Development

Run these commands from the repository root with Node.js and npm installed.

```bash
npm ci
npm test
npm run build
```

| Command | Extension directory | Local backend |
| --- | --- | --- |
| `npm run build:store` | `dist/extension-store/` | Removes the setting and localhost permissions |
| `npm run build:dev` | `dist/extension-dev/` | Keeps the setting and localhost permissions |

`npm run build` generates both directories and their ZIP archives. Use `dist/echo360-online-subtitle-translator-store.zip` for the Chrome Web Store.

<details>
<summary>Run the optional FastAPI backend</summary>

The extension connects directly to translation services by default. To debug locally, activate a Python virtual environment, run these commands from the repository root, then enable **使用本地后端** (Use local backend) in the development build’s settings.

```powershell
cd backend
python -m pip install -r requirements.txt
# Replace EXTENSION_ID with the development build ID from chrome://extensions/
$env:ECHO360_ALLOWED_ORIGINS = "chrome-extension://EXTENSION_ID"
python -m uvicorn app:app --host 127.0.0.1 --port 8765 --reload
```

These commands use PowerShell. On macOS and Linux, use `export ECHO360_ALLOWED_ORIGINS="chrome-extension://EXTENSION_ID"`. Separate additional development origins with commas and include the scheme and port.

The bundled translator saves completed batches locally in `backend/.cache/`. After a page reload or backend restart, click **Load translated subtitles** with the same subtitles and settings to resume. **Translate again** clears that job’s progress and starts over. Requests interrupted before their results were saved may incur another charge.

Open the [health endpoint](http://127.0.0.1:8765/health) to check that the server is running.

</details>

## Acknowledgments

Thanks to [Noto CJK](https://github.com/notofonts/noto-cjk) for the bundled Simplified Chinese subtitle font.

[Subtitle rendering](docs/subtitle-rendering.md) · [Chrome Web Store notes](CHROME_STORE.md) · [GPL-3.0 license](LICENSE)

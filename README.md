# 划词朗读小玩具（Selection Read Aloud）

一个给英语学习用的 Windows 桌面划词翻译与朗读小工具：在 ChatGPT、Obsidian 或豆包里用鼠标选中文字，旁边会弹出一个小卡片，中英互译并朗读英文；双击单词还能看音标和简洁释义。适合背单词、练雅思听力、准备四六级和考研英语，也适合读英文材料时随手查词、听发音。定位就是自用、好玩、够快，不是商业软件。

![选中英文单词并朗读](docs/demo-en.png)

![选中中文词语显示英文表达](docs/demo-zh.png)

## 下载使用

不想折腾 Python 的话，直接去 [Releases](https://github.com/houyvtao/selection-read-aloud/releases/latest) 下载最新的 `SelectionReadAloud-v0.1.4-win64.zip`，解压后双击 `SelectionReadAloud.exe`。只支持 Windows 10 / 11，需要联网；程序没有代码签名，首次运行 Windows 可能弹 SmartScreen 提示，点“更多信息 → 仍要运行”即可。

## 它能做什么

- 支持 **ChatGPT、Obsidian、豆包** 的 Windows 桌面窗口（豆包主窗口和小对话浮窗都可用）。
- 拖选整句：英文显示中文翻译，中文显示英文翻译；所有朗读统一读英文。
- 双击单词：英文单词在顶部“复制”按钮右边显示英式音标，下面显示简洁中文释义；中文词语在“复制”按钮右边显示首个英文表达的英式音标，下面列出多个意思相近的英文表达。顶部操作行从左到右是“播放朗读 → 复制 → 音标 → ×”。词性只写 `v.`、`n.`、`adj.` 这类缩写，同一词性的多个意思用分号连成一行。
- 默认静音：弹出卡片时不会自动出声，后台会提前开始接收语音流；点顶部“播放朗读”按钮后边接收边解码播放，不再等整段音频下载完，长段落也能更早听到第一句；再点一次熄灭并立即停止，下次点亮从头重播。
- 整段文字仍然只发一次 Edge TTS 请求，保留自然语调和句间停顿；播放时直接解码原始 MP3 流，不二次转码。
- 复制：顶部“复制”按钮会把当前选中的原文复制到剪贴板，随后卡片立刻收起并清掉选区高亮；如果正在朗读，声音会继续播完再清缓存。
- 声音使用微软 Edge 在线神经语音 `en-GB-HollieNeural`（英式女声，接近雅思听力风格）。
- 卡片可以按住拖动；点旁边空白处收起卡片，如果正在朗读，声音会继续播完。
- 点右上角 `×` 会停止朗读、收起卡片，并清掉当前应用里的选区高亮；按 `Esc` 也会停止朗读并收起卡片。
- 屏幕右下角有托盘图标，可以暂停/恢复或退出。

## 运行环境

- Windows 10 / 11
- Python 3.11 及以上（开发和测试用的是 Python 3.13）
- 需要联网：翻译、语音和词典都调用在线服务

## 直接运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

启动后程序会缩到系统托盘，在支持的窗口里选中文字就会弹出卡片。

## 打包成 exe

```powershell
pip install -r requirements-dev.txt
pyinstaller SelectionReadAloud.spec --noconfirm
```

打包结果在 `dist\SelectionReadAloud\SelectionReadAloud.exe`，整个文件夹一起拷走即可使用。

## 使用小提示

- ChatGPT 和豆包主窗口通过 Windows 无障碍接口读取选区；Obsidian 和豆包小对话浮窗会临时复制一次选中文字，然后立刻恢复你原来的剪贴板内容。
- 在 Obsidian 里单击不会出卡片，只有拖选、双击/三击这类真的产生选区的动作才会触发。
- 如果某个应用更新后行为变了（比如窗口结构或选区接口改动），读取选区或清高亮可能需要跟着调整。
- 想关闭开机自启，删除启动文件夹里的快捷方式即可。

## 已知限制

- 只支持 Windows，并且目前只监听 ChatGPT、Obsidian、豆包这三个应用。
- 依赖的 Edge 翻译、Edge 在线语音和有道词典接口都不是本项目的服务，对方改规则、限流或调整接口时可能失效。
- 单文件程序没有代码签名，第一次在别的电脑上运行时 Windows 可能会弹 SmartScreen 提示；不放心的可以自己按上面的步骤从源码运行或打包。
- 日志写在 `%LOCALAPPDATA%\ChatGPTReadAloud\helper.log`，遇到问题可以先看这个文件。

## 隐私说明

- 你选中的文字会被发送到微软 Edge 翻译 / Edge 在线语音服务以及有道词典接口，用来翻译、查词和生成朗读音频；程序没有自己的服务器，也不会额外上传其他内容。
- Obsidian 和豆包小对话浮窗会短暂占用系统剪贴板来读取选中文字，读取后立即还原原来的剪贴板内容。
- 项目不收集账号信息，不包含任何 API Key 或个人凭据。

## 免责声明

这是一个个人维护的非官方开源小项目，与 OpenAI、Microsoft、Obsidian、字节跳动 / 豆包均无关联，也不代表它们的官方立场。第三方应用名称仅用于说明兼容范围。

## License

[MIT](LICENSE)
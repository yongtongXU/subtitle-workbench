# 在 Orin 上部署字幕识别网页

Mac 浏览器可以浏览 NAS 目录、跨目录勾选影片，再把它们一次提交给 Orin。默认由 Qwen3-ASR-1.7B 识别对白，Qwen3-ForcedAligner-0.6B 生成时间轴。完成后，字幕写回 NAS 上的影片目录，例如 `电影.mkv` 对应 `电影.srt`。已有同名 SRT 会保留。

从旧版升级时，先让识别队列结束，再将新包解压到部署目录。保留现有网页密码和 API 设置，将原启动参数填入 `config.json`。已有 API 设置时，把 `api_config` 指向原文件。使用 systemd 的部署可按下文更新启动命令。

## 1. 在 Orin 挂载飞牛共享

在飞牛启用 SMB，并为挂载账号开启影片目录的读取和写入权限。在 Orin 执行以下命令，把示例 IP、共享名和用户名换成自己的。`mount` 会提示输入 NAS 密码。

```bash
sudo apt install cifs-utils ffmpeg unzip
sudo mkdir -p /mnt/feiniu
sudo mount -t cifs '//192.168.1.20/影视' /mnt/feiniu \
  -o "username=nasuser,uid=$(id -u),gid=$(id -g)"
ls /mnt/feiniu
```

如果 Orin 已经挂载了 SMB 或 NFS，可以直接把 `media_root` 设为现有路径。媒体根目录本身是挂载点时用 `"require_mount": true`。使用挂载点下的子目录时设为 `false`。

## 2. 准备 Orin 的 Python 环境

使用 Python 3.9 或更高版本。激活准备运行网页的 Python 环境，安装与 JetPack 对应的 CUDA 版 PyTorch。先确认第一条命令输出 `True`，再安装 Qwen。首次识别会自动下载模型，也可以把 `recognition.model` 和 `recognition.aligner` 指向提前下载的本地目录。 [NVIDIA Jetson PyTorch 安装](https://docs.nvidia.com/deeplearning/frameworks/install-pytorch-jetson-platform/) · [Qwen3-ASR 模型说明](https://github.com/QwenLM/Qwen3-ASR)

```bash
python3 -c 'import torch; print(torch.cuda.is_available())'
python3 -m pip install 'qwen-asr==0.0.6' 'jieba==0.42.1'
python3 -c 'from qwen_asr import Qwen3ASRModel; print("Qwen3-ASR OK")'
```

## 3. 从 Mac 打开网页

把部署包传到 Orin 并解压。在解压后的 `orin-subtitles` 目录里，首次部署时执行以下命令。

```bash
cp config.example.json config.json
(umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(18))' > .web-password)
```

在 `config.json` 中把 `python` 设为 Orin 虚拟环境的 Python 路径，并填好 `media_root`。要在局域网直接访问，设置 `"listen": "0.0.0.0"` 和 `"password_file": "./.web-password"`。运行 `./start` 后，从 Mac 打开 `http://ORIN_IP:8765`。用户名为 `orin`，密码可在 Orin 上查看 `cat .web-password`。

## 4. 给一个目录或多部影片生成字幕

- **选择目录**打开文件夹选择器，可在允许的媒体位置中切换。在 `browse_roots` 中添加其他位置。Mac 可加入已挂载的外部磁盘或 NAS 目录，例如 `/Volumes/影视`。队列中的影片继续使用提交时的目录。
- **包含子文件夹**把当前目录下各级子文件夹里的影片平铺出来，列表同时显示每部影片所在目录。可以组合使用片名、路径和字幕状态筛选。
- **选中整个目录**把当前目录及其子文件夹中可识别的影片加入「待提交」。设置筛选条件后，可用**跨子目录选中筛选结果**。切换目录时已选影片会保留。点影片名称可为单部影片指定音轨，其余影片使用各自的默认音轨。
- 点击**加入识别队列**，Orin 按顺序逐部处理，普通识别会跳过已有同名 SRT 的影片。同一目标字幕只会有一个待处理任务。可从队列移除尚未开始的影片，也可以停止当前识别。
- 已有同名字幕的影片旁可以点**重新识别**。批量操作时勾选**包含已有同名字幕的影片**，再选中要重识别的影片。任务成功生成新版时，会在同目录备份相应旧版并写回原文件名。队列会显示备份文件名。若同时选择翻译，`影片.zh.srt` 也会重新生成并备份。
- 影片旁或已完成任务下的**查看字幕**会显示 SRT 的时间轴和文字，也可以搜索字幕。若同一影片有多个 SRT，可以在预览中切换。识别完成后，在飞牛影视播放器的字幕菜单加载影片旁的 `.srt`。

新增的中文字幕会按词语边界分句，优先使用识别出的标点和停顿。 [Jieba 中文分词](https://github.com/fxsjy/jieba)

关闭浏览器时队列会继续处理。队列和记录保存在运行中的服务内。服务重启后，可以重新选择整个目录，已完成并写入 SRT 的影片会被跳过。

## 日语字幕翻译为简体中文

在待提交区的**翻译方式（日译中）**中选择**本地模型**或**在线 API**。工作台先保存 `影片.srt`，再翻译并保存 `影片.zh.srt`。两份字幕使用相同时间轴。若已有日文 SRT，可打开**查看字幕**，选中日文文件，选择翻译方式和模型后点**翻译此日文字幕为中文**。

翻译时会检查每条译文，自动重试缺失、残留日语假名或只有标点的对白。已有对应的中文字幕时，在**查看字幕**中选中日文原字幕，再点**补译遗漏并备份旧版**。补译保留已有译文和时间轴，写回 `影片.zh.srt` 前会在同目录保留一份 `.orin-zh-backup-*.srt`。若仍有条目无法通过检查，任务会报出条目编号并保留当前字幕。

在 Orin 上，先按 JetPack 版本安装并启动本机 Ollama，然后运行 `ollama pull qwen3:8b`。把 `translation.backend` 设为 `ollama`，把 `translation.model` 设为 `qwen3:8b`。工作台访问同一设备的 `127.0.0.1:11434`。 [NVIDIA Jetson Ollama 指南](https://github.com/NVIDIA-AI-IOT/jetson-ai-lab/blob/main/src/content/tutorials/fundamentals/ollama.md)

在 Apple Silicon Mac 上，在同一 Python 环境安装 `mlx-lm==0.32.2`，把 `translation.backend` 设为 `mlx`，再将 `translation.model` 指向已经下载的 MLX 模型目录。 [MLX-LM 文档](https://github.com/ml-explore/mlx-lm)

## 选择本地模型

**识别方式**和**翻译方式**各自选择本地模型或在线 API。选择本地后，下面的下拉菜单用于指定本次任务的模型。已有日文字幕的翻译或补译也可在字幕预览中单独选模型。

示例配置提供 Qwen3-ASR-1.7B 和 Qwen3-ASR-0.6B。编辑 `recognition.local_models` 和 `translation.local_models` 可添加备选模型。每组的 `model` 决定默认模型。

## 在线 API

在网页顶部打开**API 设置**，分别填写要启用的 Base URL、模型 ID 和 API Key。Base URL 填到提供商给出的 API 前缀，例如 `https://api.groq.com/openai/v1`。工作台会追加具体接口路径。

- **在线识别**使用 `/audio/transcriptions`。工作台把音轨分成约 30 秒的 WAV 片段。选用 `gpt-transcribe` 时，OpenAI 返回识别文本，工作台用本地 Qwen3-ForcedAligner-0.6B 将文本与同一音频片段对齐。其他模型需提供带时间戳的 `verbose_json`，例如 Groq 的 `whisper-large-v3`。 [OpenAI 转写文档](https://developers.openai.com/api/docs/guides/speech-to-text) · [Qwen 时间对齐说明](https://github.com/QwenLM/Qwen3-ASR#forcedaligner-usage) · [Groq 语音识别文档](https://console.groq.com/docs/speech-to-text)
- **在线翻译**使用 `/chat/completions` 的纯文本模型，例如阿里云百炼 OpenAI 兼容接口里的 Qwen 模型。工作台分批提交字幕文字，保留原时间轴并对漏译条目重试。新译和补译都可以选择在线 API。 [百炼 OpenAI 兼容接口](https://help.aliyun.com/en/model-studio/compatibility-of-openai-with-dashscope)

配置好后，在提交影片前分别选择**识别方式**和**翻译方式**。本地和在线可以混用。使用 `gpt-transcribe` 时，需要按设备安装本地时间对齐环境。Orin 使用与 JetPack 配套的 CUDA PyTorch 和 `qwen-asr`，Apple Silicon Mac 使用 `mlx-qwen3-asr[aligner]`。对齐沿用 `recognition.backend` 和 `recognition.aligner`。若使用直接返回时间戳的在线识别模型和在线翻译，服务端有 Python 3.9 和 FFmpeg 即可。在线请求按提供商的规则计费或限流。

使用 OpenAI 官方 API 时，两栏的 Base URL 都填 `https://api.openai.com/v1`，在线识别可填 `gpt-transcribe`，在线翻译可填 `gpt-6-luna`。原有的 `whisper-1` 仍可通过接口获取时间戳，OpenAI 计划于 2027 年 2 月 26 日停用这一模型。 [GPT-6 Luna 模型文档](https://developers.openai.com/api/docs/models/gpt-6-luna) · [OpenAI 音频转写文档](https://developers.openai.com/api/docs/guides/speech-to-text#timestamps)

Mac 本机试用可直接保存 API 设置。Orin 局域网页面可以使用已经配置的服务，要新增或修改密钥时通过下方的 SSH 隧道打开 Orin 的本机地址。若 Mac 自己的工作台已占用 8765，可把隧道的本地端口改为 8766，再打开 `http://127.0.0.1:8766`。密钥保存在服务端权限为 `0600` 的 `.local/online-api.json` 中。部署目录不可写时，可把 `api_config` 指向服务账号可写目录里的设置文件。

## 在 Apple Silicon Mac 本地试用

在 Mac 上，准备 Python 3.10 或更新版本和 FFmpeg。在解压后的项目目录安装 MLX 依赖，并首次创建启动配置。 [mlx-qwen3-asr 使用说明](https://pypi.org/project/mlx-qwen3-asr/)

```bash
python3 -m venv .runtime/venv
.runtime/venv/bin/python -m pip install -r requirements-mac.txt
cp config.example.json config.json
```

在 `config.json` 中设置 `"python": "./.runtime/venv/bin/python"`、`"require_mount": false` 和 `"recognition"` 里的 `"backend": "mlx"`，并将 `media_root` 改为本机的影片目录。运行 `./start` 后按回车打开工作台。

### 用 SSH 隧道访问

局域网直连使用 HTTP。若用 SSH 加密访问，在 Orin 上把 `listen` 设为 `127.0.0.1`，然后在 Mac 开另一个终端运行下面的命令。打开本机字幕网页时保持隧道终端运行。 [本机字幕网页](http://127.0.0.1:8765/)

```bash
ssh -N -L 8765:127.0.0.1:8765 orin@ORIN_IP
```

### 开机时启动网页

先确认 NAS 已通过系统挂载配置随 Orin 开机，并在 `config.json` 中填写虚拟环境的 Python。把下面的内容保存为 `/etc/systemd/system/orin-subtitles.service`，再替换服务账号和部署目录。

```ini
[Unit]
Description=Orin subtitle web console
After=network-online.target
Wants=network-online.target
RequiresMountsFor=/mnt/feiniu

[Service]
User=orin
WorkingDirectory=/home/orin/orin-subtitles
ExecStart=/home/orin/orin-subtitles/start --foreground
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now orin-subtitles
journalctl -u orin-subtitles -f
```

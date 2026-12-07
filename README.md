# 字幕工作台

为本地和 NAS 影片批量生成外挂 SRT。语音识别和日译中可以分别使用本地模型或在线 API。Apple Silicon 使用 MLX，支持 CUDA 的 Linux 设备使用 PyTorch。

## 启动

```sh
./start
```

启动器自动启动服务并显示终端菜单。按回车打开网页，按 `3` 停止，按 `1` 再次启动。按 `q` 或 Ctrl+C 退出菜单并停止本次启动的服务。

用于 systemd 或需要在终端查看实时日志时，运行 `./start --foreground`。工作台默认地址是 [http://127.0.0.1:8765](http://127.0.0.1:8765/)。

## 配置

首次部署时复制 `config.example.json` 为 `config.json`，设置本机的 `python`、`media_root`、模型和监听地址。可以用 `./start --config /路径/配置.json` 加载另一份配置。文件路径可以写成相对于配置文件的路径。本地模型目录以 `./`、`../`、`~/` 或 `/` 开头。

- `recognition` 和 `translation` 分别设置运行后端、默认模型和下拉菜单里的备选模型。
- `api_config` 指向网页保存的 API 设置，默认在私有目录 `.local/online-api.json`。
- `browse_roots` 是允许从网页选择的其他目录。要使用工作台自动下载本地模型，请将 `offline_models` 设为 `false`。
- 局域网访问使用 `username` 和 `password_file` 配置登录。更换部署目录时可以沿用原密码文件。

`config.example.json` 随源码提交。实际 `config.json`、密钥、本地运行目录、模型权重、字幕和部署包由各台机器单独保存。

在 Apple Silicon Mac 上新建环境时，可用 Homebrew 的 Python 创建虚拟环境，再安装 `requirements-mac.txt`。Linux 部署和 NAS 挂载步骤见部署说明。 [部署说明](docs/deployment.md)

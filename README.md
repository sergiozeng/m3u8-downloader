# M3U8 视频下载器（yt-dlp + PyQt5）

Windows 下的图形化 M3U8 / HLS 下载工具，基于 `yt-dlp` 与 `PyQt5`。双击 `启动M3U8下载器.bat` 即可运行。

## 功能

- 批量粘贴 m3u8 链接（支持一段文字中夹带链接、带 `?token=` 查询串的链接）
- 自动选取最高可用画质（`--format best`，不预探测分辨率）
- 并发分片数、录制时长（直播）、输出目录与文件名模板可配置
- 可选代理、Referer、User-Agent、Cookies、转封装 MP4、保留分片
- 剪贴板监听、下载队列、进度/速度/日志实时显示、QSettings 配置持久化

## 目录结构

```
.
├── 启动M3U8下载器.bat   # Windows 启动脚本（自动查找 Python）
├── m3u8_gui.py          # 主程序
├── requirements.txt     # Python 依赖
└── .gitignore           # 忽略名单（含凭据与媒体文件）
```

## 环境要求

- Windows 10/11
- Python 3.8+
- `yt-dlp`（程序同目录放 `yt-dlp.exe`，或安装后加入 PATH）
- 可选：`ffmpeg`（需要转封装/合并时）

## 安装与使用

方式 A（推荐，一键启动）：

```bat
python -m pip install -r requirements.txt
```

再把 `yt-dlp.exe` 放到本目录，双击 `启动M3U8下载器.bat`。

方式 B（虚拟环境）：

```bat
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
启动M3U8下载器.bat
```

方式 C（直接用命令启动）：

```bat
python m3u8_gui.py
```

代理默认关闭；需要时在「高级设置 → 代理」勾选并填写地址，例如 `http://127.0.0.1:7890`。Cookies 通过界面选择本地 `cookies.txt`，不要把真实 cookies 提交到仓库。

## 常见问题

- **状态栏提示「未找到 yt-dlp」**：把 `yt-dlp.exe` 放在 `m3u8_gui.py` 同目录，或执行 `python -m pip install -U yt-dlp` 后重开程序。
- **提示缺少 PyQt5**：执行 `python -m pip install -r requirements.txt`。
- **中文路径乱码**：程序已设置 `PYTHONIOENCODING=utf-8` 与 `--encoding utf-8`，请勿手动去掉。

## 免责声明

本工具仅用于下载你有权访问的公开或授权流媒体内容。使用者需自行遵守目标站点的服务条款与当地法律法规，作者不对滥用行为承担责任。

## 许可证

未附带 LICENSE 文件，默认保留所有权利；如需开源，请在仓库根目录添加 LICENSE（如 MIT / Apache-2.0）。

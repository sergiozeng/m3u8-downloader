# -*- coding: utf-8 -*-
"""
M3U8 视频下载器 (GUI)
============================================================
基于 yt-dlp + PyQt5 的 m3u8 / HLS 下载工具。

设计要点（均为针对本机 yt-dlp 2026.10.21 的实测结论）：

1. 直接用 `--format best` 下载，不预先探测清晰度。
   m3u8 主列表的分辨率常常拿不到（没有 RESOLUTION 属性时 yt-dlp 报
   unknown），此时 `--format-sort res:1080` 会静默失效、
   `best[height<=720]` 会直接报错；而 best 选中的正是码率最高、
   也就是画质最高的那一档。

2. HLS 的每个变体本身就是音视频合流的，
   所以不需要 bestvideo+bestaudio（那是 YouTube 的做法）。

3. 用「列表参数 + shell=False」调用 yt-dlp，
   避免中文 / 空格路径在 shell 里的引号与转义坑。

4. 加 `--encoding utf-8`，保证日志中的中文路径不乱码
   （不加时 "我的视频.mp4" 会显示成乱码）。

5. m3u8 原生下载产出的是 MPEG-TS 装在 MP4 里，
   yt-dlp 会自动执行 [FixupM3u8] 修正封装，无需外部 ffmpeg 二次处理；
   需要统一转封装时用内置的 --remux-video mp4。
"""

import os
import re
import sys
import time
import shutil
import subprocess

from PyQt5.QtCore import QThread, pyqtSignal, QSettings, QTimer, Qt
from PyQt5.QtGui import (
    QFont, QTextCursor, QKeySequence, QColor, QBrush, QTextCharFormat
)
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGroupBox, QLabel, QLineEdit, QPushButton,
    QComboBox, QCheckBox, QFileDialog, QPlainTextEdit, QMessageBox,
    QProgressBar, QGridLayout, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QDialog, QDialogButtonBox,
    QSpinBox
)

# ---------------------------------------------------------------- 常量

APP_NAME = "M3U8 下载器"
ORG_NAME = "yt-dlp-gui"
SETTINGS_ORG = "M3U8Downloader"

# 默认代理：为空表示直连。需要时在界面「高级设置 → 代理」中填写，例如
# http://127.0.0.1:7890 或 socks5://127.0.0.1:1080
DEFAULT_PROXY = ""

# yt-dlp 可执行文件的候选位置（优先脚本同目录，其次 PATH）
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
YTDLP_CANDIDATES = [
    os.path.join(_APP_DIR, "yt-dlp.exe"),
    os.path.join(_APP_DIR, "yt-dlp"),
]

# Windows 保留文件名
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}

VIDEO_EXTS = (".mp4", ".mkv", ".ts", ".webm", ".mov", ".flv", ".avi", ".m4v", ".mpg", ".mpeg")

# 进度解析
RE_PCT = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)\s*%")
RE_SPEED = re.compile(r"\bat\s+([\d.]+(?:[KMGT]i?B)/s)", re.I)
RE_ETA = re.compile(r"ETA\s+(\d+(?::\d+)+|Unknown)", re.I)
RE_DEST = re.compile(r"\[download\]\s+Destination:\s+(.+)$")

# 从任意文本里识别 m3u8 地址（支持 ?token=xxx 之类的查询串）
RE_M3U8 = re.compile(r'https?://[^\s"\'<>]+?\.m3u8(?:[?#][^\s"\'<>]*)?', re.I)


# ---------------------------------------------------------------- 工具函数

def find_yt_dlp():
    """定位 yt-dlp 可执行文件。"""
    for p in YTDLP_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    found = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    return found


def sanitize_filename(name, default="video"):
    """把任意文字转成安全的 Windows 文件名。"""
    name = (name or "").strip()
    # 去掉路径分隔符与非法字符
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    # 去掉首尾空格与结尾的点（Windows 不允许）
    name = name.strip().rstrip(".").strip()
    if not name:
        return default
    # 保留扩展名的处理交给调用方，这里只保证主名安全
    stem, ext = os.path.splitext(name)
    if stem.upper() in RESERVED_NAMES:
        stem = "_" + stem
    return stem + ext


def strip_video_ext(name):
    """去掉末尾的视频扩展名（只处理常见视频后缀）。"""
    stem, ext = os.path.splitext((name or "").strip())
    if ext.lower() in VIDEO_EXTS and stem:
        return stem
    return (name or "").strip()


def guess_name_from_url(url, fallback="video"):
    """
    从 m3u8 链接猜一个默认文件名。

    取 URL 路径最后一段，去掉 .m3u8 / .ts 等流文件后缀。
    例如 https://x.com/hls/ep01.m3u8  -> ep01
    猜不到时用 fallback。
    """
    try:
        path = url.split("?")[0].split("#")[0].rstrip("/")
        tail = path.split("/")[-1]
    except Exception:
        tail = ""
    # 去掉 m3u8 / m3u 等播放列表后缀，以及视频扩展名
    for ext in (".m3u8", ".m3u", ".ts"):
        if tail.lower().endswith(ext):
            tail = tail[: -len(ext)]
            break
    else:
        tail = strip_video_ext(tail)
    tail = sanitize_filename(tail, default="")
    return tail or fallback


def extract_m3u8_urls(text):
    """
    从剪贴板文本里提取 m3u8 地址。

    支持：纯链接、一行一个、一段文字里夹着链接、带 ?token= 查询串。
    返回去重后按出现顺序排列的链接列表。
    """
    if not text:
        return []
    out, seen = [], set()
    for line in str(text).splitlines():
        line = line.strip()
        if not line:
            continue
        # 整行就是一个链接（含查询串）时直接取，避免正则把 ? 后的内容截断
        if re.match(r'^https?://\S+?\.m3u8(?:[?#]\S*)?$', line, re.I):
            cand = line
        else:
            cand = RE_M3U8.search(line)
            cand = cand.group(0) if cand else ""
        cand = cand.strip().rstrip("'\"),.;。")
        if cand and cand.lower() not in seen:
            seen.add(cand.lower())
            out.append(cand)
    return out


def parse_name_template(raw):
    """
    把用户输入的示例文件名解析成 (模板, 示例中的数字)。

    '第1集'  -> ('第{n}集', 1)
    '第{n}集' -> ('第{n}集', None)
    '剧集'   -> ('剧集{n}', None)
    空串     -> ('第{n}集', 1)
    """
    raw = (raw or "").strip()
    if not raw:
        return "第{n}集", 1
    if "{n}" in raw:
        return raw, None
    m = re.search(r"\d+", raw)
    if m:
        return raw[:m.start()] + "{n}" + raw[m.end():], int(m.group())
    return raw + "{n}", None


def format_name(template, n):
    """用序号替换模板里的 {n}。"""
    try:
        return template.replace("{n}", str(n))
    except Exception:
        return str(n)


# ---------------------------------------------------------------- 命名对话框

class NamingDialog(QDialog):
    """粘贴首批链接时弹出：设定连续文件名的模板、起始序号与升降序。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("设置批量文件名")
        self.setMinimumWidth(430)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        tip = QLabel(
            "输入一个示例文件名（请带数字，例如 第1集），\n"
            "后续链接会自动按顺序编号。")
        tip.setStyleSheet("color:#555;")
        lay.addWidget(tip)

        row_tpl = QHBoxLayout()
        row_tpl.addWidget(QLabel("示例文件名"))
        self.tpl_edit = QLineEdit("第1集")
        self.tpl_edit.setPlaceholderText("例如 第1集 / EP01 / 第{n}集")
        row_tpl.addWidget(self.tpl_edit, 1)
        lay.addLayout(row_tpl)

        row_cfg = QHBoxLayout()
        row_cfg.addWidget(QLabel("起始序号"))
        self.start_spin = QSpinBox()
        self.start_spin.setRange(0, 99999)
        self.start_spin.setValue(1)
        row_cfg.addWidget(self.start_spin)
        row_cfg.addSpacing(14)
        row_cfg.addWidget(QLabel("顺序"))
        self.order_combo = QComboBox()
        self.order_combo.addItem("升序（1 → 2 → 3 …）", 1)
        self.order_combo.addItem("降序（3 → 2 → 1 …）", -1)
        row_cfg.addWidget(self.order_combo, 1)
        lay.addLayout(row_cfg)

        self.preview = QLabel("")
        self.preview.setStyleSheet("color:#1565c0;")
        lay.addWidget(self.preview)

        # 示例名里带数字时，自动把起始序号同步为该数字
        self.tpl_edit.textChanged.connect(self._on_text_changed)
        self.start_spin.valueChanged.connect(lambda _: self._update_preview())
        self.order_combo.currentIndexChanged.connect(lambda _: self._update_preview())

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

        self._update_preview()

    def _on_text_changed(self, _text):
        _tpl, detected = parse_name_template(self.tpl_edit.text())
        if detected is not None and detected != self.start_spin.value():
            self.start_spin.blockSignals(True)
            self.start_spin.setValue(detected)
            self.start_spin.blockSignals(False)
        self._update_preview()

    def _update_preview(self):
        tpl, _ = parse_name_template(self.tpl_edit.text())
        start = self.start_spin.value()
        step = self.order_combo.currentData() or 1
        names = [format_name(tpl, start + step * i) for i in range(3)]
        self.preview.setText("预览：" + "   →   ".join(names) + "   …")

    def get_config(self):
        """返回 (模板, 起始序号, 步长)。"""
        tpl, _detected = parse_name_template(self.tpl_edit.text())
        return (
            tpl,
            self.start_spin.value(),
            self.order_combo.currentData() or 1,
        )


# ---------------------------------------------------------------- 表格控件

class TaskTable(QTableWidget):
    """任务表格：每行一个链接 + 一个文件名。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setColumnCount(3)
        self.setHorizontalHeaderLabels(["链接", "文件名", "状态"])
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setAlternatingRowColors(True)
        self.setEditTriggers(QAbstractItemView.DoubleClicked
                             | QAbstractItemView.EditKeyPressed
                             | QAbstractItemView.SelectedClicked)
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.Interactive)
        header.setSectionResizeMode(2, QHeaderView.Interactive)
        self.setColumnWidth(1, 220)
        self.setColumnWidth(2, 90)

    def dropEvent(self, event):
        """把多行文本拖进来时，按行拆成多条任务。"""
        text = event.mimeData().text()
        urls = [l.strip() for l in text.splitlines() if l.strip()]
        if len(urls) > 1:
            self.parent().add_tasks(urls)
            event.accept()
            return
        super().dropEvent(event)

    def keyPressEvent(self, event):
        """Ctrl+V 粘贴多行时，按行拆成多条任务。"""
        if event.matches(QKeySequence.Paste):
            text = QApplication.clipboard().text()
            urls = [l.strip() for l in text.splitlines() if l.strip()]
            if len(urls) > 1:
                self.parent().add_tasks(urls)
                return
        super().keyPressEvent(event)


# ---------------------------------------------------------------- 后台线程

class DownloadThread(QThread):
    """执行下载。"""
    line = pyqtSignal(str)
    progress = pyqtSignal(int, str, str)   # 百分比, 速度, 剩余时间
    done = pyqtSignal(bool, str, str)      # 是否成功, 提示, 产物路径

    def __init__(self, args, parent=None):
        super().__init__(parent)
        self.args = args
        self.proc = None
        self._stopped = False

    def stop(self):
        """请求中止下载。"""
        self._stopped = True
        proc = self.proc
        if not proc or proc.poll() is not None:
            return
        # 只 terminate 父进程不够：yt-dlp.exe 是 PyInstaller 打包的启动器，
        # 子进程仍持有 stdout 管道，读取循环会一直阻塞到子进程自己退出。
        # 因此 Windows 下用 taskkill /T 杀整个进程树，并主动关掉管道。
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass

    def run(self):
        product = ""
        try:
            self.line.emit("$ " + " ".join(self.args))
            self.proc = subprocess.Popen(
                self.args,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                shell=False, bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            # 进度行节流：yt-dlp 用 --newline 时每秒能吐几十行进度，
            # 若每行都跨线程发信号 + 主线程写日志，批量下载就会积压卡死。
            last_pct = -1
            last_prog_ts = 0.0
            last_log_ts = 0.0
            try:
                for raw in self.proc.stdout:
                    line = raw.rstrip()
                    if not line:
                        continue

                    m_dest = RE_DEST.search(line)
                    if m_dest:
                        product = m_dest.group(1).strip()
                        self.line.emit(line)
                        continue

                    m_pct = RE_PCT.search(line)
                    if m_pct:
                        pct = int(float(m_pct.group(1)))
                        sp = RE_SPEED.search(line)
                        eta = RE_ETA.search(line)
                        now = time.monotonic()
                        # 进度条：百分比一变就刷新，同一档最多 0.25s 一次
                        if pct != last_pct or now - last_prog_ts >= 0.25:
                            self.progress.emit(
                                pct,
                                sp.group(1) if sp else "",
                                eta.group(1) if eta else "",
                            )
                            last_pct = pct
                            last_prog_ts = now
                        # 日志里的进度行：每 0.6s 最多写一条
                        if now - last_log_ts >= 0.6:
                            self.line.emit(line)
                            last_log_ts = now
                        continue

                    # 非进度行（错误 / 警告 / 完成摘要等）全部保留
                    self.line.emit(line)
                self.proc.wait()
            except (ValueError, OSError):
                # 停止时管道被主动关闭，属正常情况
                pass

            if self._stopped:
                self.done.emit(False, "已停止", product)
            elif self.proc.returncode == 0:
                self.done.emit(True, "下载完成", product)
            else:
                self.done.emit(False, f"yt-dlp 退出码 {self.proc.returncode}", product)
        except Exception as exc:  # noqa: BLE001
            self.done.emit(False, f"运行出错: {exc}", product)


# ---------------------------------------------------------------- 主窗口

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.ytdlp = find_yt_dlp()
        self.settings = QSettings(SETTINGS_ORG, "M3U8Downloader")
        self.worker = None
        self.last_product = ""
        self.current_row = None
        self.queue = []
        self.queue_total = 0
        self.queue_index = 0
        # 连续命名状态：{"tpl":..., "next":..., "step":...}
        # None 表示本批尚未设定，贴首个链接时会弹出命名对话框
        self.naming = None
        self._last_progress_log = 0.0
        # 剪贴板监听状态
        self.clipboard = QApplication.clipboard()
        self._clip_lock = False          # 防止监听回调重入（弹命名框时）
        self._clip_seen = set()          # 已自动贴入过的链接指纹
        self._clip_last_text = ""        # 上次处理过的剪贴板内容

        self.setWindowTitle(APP_NAME)
        self.resize(980, 820)
        self.build_ui()
        self.load_settings()
        self.update_env_status()

    # ------------------------------------------------------------ UI 构建

    def build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 14, 14, 12)
        outer.setSpacing(10)

        # ---- 标题
        title = QLabel(APP_NAME)
        title.setFont(QFont("Microsoft YaHei UI", 14, QFont.Bold))
        outer.addWidget(title)

        # ---- 任务列表
        grp_link = QGroupBox("任务列表")
        lay_link = QVBoxLayout(grp_link)
        lay_link.setSpacing(7)

        # 工具条
        row_tools = QHBoxLayout()
        btn_paste = QPushButton("粘贴链接")
        btn_paste.setToolTip("从剪贴板读取，每行一个链接（也可直接拖拽文本到表格）")
        btn_paste.clicked.connect(self.on_paste_urls)
        row_tools.addWidget(btn_paste)

        btn_add = QPushButton("添加空行")
        btn_add.clicked.connect(lambda: self.add_tasks([]))
        row_tools.addWidget(btn_add)

        btn_del = QPushButton("删除选中")
        btn_del.clicked.connect(self.on_delete_rows)
        row_tools.addWidget(btn_del)

        btn_clear = QPushButton("清空")
        btn_clear.clicked.connect(self.on_clear_rows)
        row_tools.addWidget(btn_clear)

        self.count_label = QLabel("共 0 条任务")
        self.count_label.setStyleSheet("color:#666;")
        row_tools.addSpacing(12)
        row_tools.addWidget(self.count_label)
        row_tools.addStretch(1)

        self.chk_clipboard = QCheckBox("监听剪贴板")
        self.chk_clipboard.setToolTip(
            "开启后：复制 m3u8 地址会自动贴入任务列表。\n"
            "第一条会弹出命名框，之后按规则自动编号")
        self.chk_clipboard.toggled.connect(self.on_clipboard_toggle)
        row_tools.addWidget(self.chk_clipboard)

        self.hint_label = QLabel("默认下载最高可用清晰度")
        self.hint_label.setStyleSheet("color:#666;")
        row_tools.addWidget(self.hint_label)
        lay_link.addLayout(row_tools)

        # 表格
        self.table = TaskTable(self)
        self.table.itemChanged.connect(self.on_item_changed)
        lay_link.addWidget(self.table)
        outer.addWidget(grp_link, 1)

        # ---- 输出
        grp_out = QGroupBox("输出")
        grid = QGridLayout(grp_out)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(7)

        grid.addWidget(QLabel("保存目录"), 0, 0)
        self.out_dir = QLineEdit()
        self.out_dir.setPlaceholderText("所有任务统一保存到这个目录")
        grid.addWidget(self.out_dir, 0, 1)
        btn_dir = QPushButton("浏览…")
        btn_dir.clicked.connect(self.on_browse_dir)
        grid.addWidget(btn_dir, 0, 2)

        self.remux_mp4 = QCheckBox("统一转封装为 MP4")
        self.remux_mp4.setChecked(True)
        self.remux_mp4.setToolTip("用 ffmpeg 无损重封装为 MP4，不重新编码")
        grid.addWidget(self.remux_mp4, 1, 1)

        self.use_template = QCheckBox("用模板")
        self.use_template.setToolTip(
            "勾选后忽略各行的文件名，改用统一模板")
        self.use_template.stateChanged.connect(self.on_template_toggle)
        grid.addWidget(self.use_template, 1, 2)

        self.template_input = QLineEdit("%(title)s.%(ext)s")
        self.template_input.setToolTip(
            "yt-dlp 输出模板，可用 %(title)s %(ext)s 等字段")
        self.template_input.setEnabled(False)
        self.template_input.setVisible(False)
        grid.addWidget(self.template_input, 2, 1, 1, 2)

        grid.setColumnStretch(1, 1)
        outer.addWidget(grp_out)

        # ---- 高级选项（勾选后展开）
        self.adv_grp = QGroupBox("高级选项")
        self.adv_grp.setCheckable(True)
        self.adv_grp.setChecked(False)
        lay_adv = QVBoxLayout(self.adv_grp)
        lay_adv.setSpacing(7)

        # 内容放在子 widget 里，取消勾选时整体隐藏
        self.adv_box = QWidget()
        lay_box = QVBoxLayout(self.adv_box)
        lay_box.setContentsMargins(0, 0, 0, 0)
        lay_box.setSpacing(7)

        row_adv = QHBoxLayout()
        row_adv.addWidget(QLabel("并发分片"))
        self.frag_n = QComboBox()
        for n in (1, 2, 4, 8, 16):
            self.frag_n.addItem(str(n), n)
        self.frag_n.setCurrentText("8")
        self.frag_n.setToolTip("并发下载的分片数量，越大越快但占用带宽")
        row_adv.addWidget(self.frag_n)

        row_adv.addSpacing(16)
        row_adv.addWidget(QLabel("录制时长(分钟)"))
        self.live_minutes = QLineEdit()
        self.live_minutes.setPlaceholderText("0 = 不限制")
        self.live_minutes.setFixedWidth(88)
        self.live_minutes.setToolTip("直播流可设置录制时长，避免无限下载")
        row_adv.addWidget(self.live_minutes)
        row_adv.addStretch(1)
        lay_box.addLayout(row_adv)

        # ---- 代理（默认关闭，按需启用）
        row_proxy = QHBoxLayout()
        self.proxy_enable = QCheckBox("启用代理")
        self.proxy_enable.setChecked(False)
        self.proxy_enable.setToolTip("勾选后填写代理地址；不勾选则直连")
        row_proxy.addWidget(self.proxy_enable)
        self.proxy = QLineEdit()
        self.proxy.setPlaceholderText(
            "如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
        self.proxy.setToolTip(
            "支持 http/https/socks5 等协议；留空则直连")
        self.proxy.setText(DEFAULT_PROXY)
        self.proxy_enable.toggled.connect(self.proxy.setEnabled)
        row_proxy.addWidget(self.proxy, 1)
        lay_box.addLayout(row_proxy)

        row_adv2 = QHBoxLayout()
        row_adv2.addWidget(QLabel("Referer"))
        self.referer = QLineEdit()
        self.referer.setPlaceholderText("部分 CDN 需要 Referer 才能取流")
        row_adv2.addWidget(self.referer, 1)
        row_adv2.addWidget(QLabel("UA"))
        self.ua = QLineEdit()
        self.ua.setPlaceholderText("User-Agent")
        row_adv2.addWidget(self.ua, 1)
        lay_box.addLayout(row_adv2)

        row_adv3 = QHBoxLayout()
        row_adv3.addWidget(QLabel("Cookies"))
        self.cookies = QLineEdit()
        self.cookies.setPlaceholderText("cookies.txt 路径")
        row_adv3.addWidget(self.cookies, 1)
        btn_ck = QPushButton("浏览…")
        btn_ck.clicked.connect(self.on_browse_cookies)
        row_adv3.addWidget(btn_ck)
        self.keep_frags = QCheckBox("保留分片")
        row_adv3.addWidget(self.keep_frags)
        lay_box.addLayout(row_adv3)

        lay_adv.addWidget(self.adv_box)
        self.adv_box.setVisible(False)
        # 折叠时只保留标题栏高度，避免留一条空白
        self.adv_grp.setMaximumHeight(self.adv_grp.sizeHint().height())
        self.adv_grp.toggled.connect(self.on_adv_toggled)
        outer.addWidget(self.adv_grp)

        # ---- 进度
        prog_row = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        prog_row.addWidget(self.progress, 1)
        self.speed_label = QLabel("")
        self.speed_label.setMinimumWidth(190)
        self.speed_label.setStyleSheet("color:#555;")
        prog_row.addWidget(self.speed_label)
        outer.addLayout(prog_row)

        # ---- 日志
        # 用 QPlainTextEdit：yt-dlp 进度行每秒数十条，QTextEdit 的
        # insertHtml 富文本重排会让主线程积压，批量下载时表现为假死。
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        self.log.setMinimumHeight(170)
        # 只保留最近 600 行，避免长时间下载内存无限增长
        self.log.setMaximumBlockCount(600)
        outer.addWidget(self.log, 1)

        # ---- 操作
        btn_row = QHBoxLayout()
        self.start_btn = QPushButton("开始下载")
        self.start_btn.setMinimumHeight(34)
        self.start_btn.clicked.connect(self.on_start)
        btn_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setMinimumHeight(34)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.on_stop)
        btn_row.addWidget(self.stop_btn)

        self.open_btn = QPushButton("打开目录")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self.on_open_dir)
        btn_row.addWidget(self.open_btn)
        btn_row.addStretch(1)
        outer.addLayout(btn_row)

        # ---- 状态栏
        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------ 环境检查

    def update_env_status(self):
        if not self.ytdlp:
            self.statusBar().showMessage(
                "未找到 yt-dlp，请将 yt-dlp.exe 放在本程序同目录或加入 PATH")
            self.start_btn.setEnabled(False)
            return
        ffmpeg = shutil.which("ffmpeg")
        msg = f"yt-dlp: {self.ytdlp}"
        if ffmpeg:
            msg += f"   |   ffmpeg: {ffmpeg}"
        else:
            msg += "   |   ffmpeg: 未安装（转封装不可用）"
        self.statusBar().showMessage(msg)

    # ------------------------------------------------------------ 设置持久化

    def load_settings(self):
        s = self.settings
        self.out_dir.setText(s.value("out_dir", ""))
        self.use_template.setChecked(s.value("use_template", False, type=bool))
        self.template_input.setText(s.value("template", "%(title)s.%(ext)s"))
        self.remux_mp4.setChecked(s.value("remux_mp4", True, type=bool))
        self.frag_n.setCurrentText(s.value("frag_n", "8"))
        self.referer.setText(s.value("referer", ""))
        self.ua.setText(s.value("ua", ""))
        self.cookies.setText(s.value("cookies", ""))
        self.keep_frags.setChecked(s.value("keep_frags", False, type=bool))
        self.live_minutes.setText(s.value("live_minutes", "0"))
        self.proxy_enable.setChecked(s.value("proxy_enable", False, type=bool))
        self.proxy.setText(s.value("proxy", DEFAULT_PROXY))
        self.chk_clipboard.setChecked(s.value("clipboard_watch", False, type=bool))

    def save_settings(self):
        s = self.settings
        s.setValue("out_dir", self.out_dir.text())
        s.setValue("use_template", self.use_template.isChecked())
        s.setValue("template", self.template_input.text())
        s.setValue("remux_mp4", self.remux_mp4.isChecked())
        s.setValue("frag_n", self.frag_n.currentText())
        s.setValue("referer", self.referer.text())
        s.setValue("ua", self.ua.text())
        s.setValue("cookies", self.cookies.text())
        s.setValue("keep_frags", self.keep_frags.isChecked())
        s.setValue("live_minutes", self.live_minutes.text())
        s.setValue("proxy_enable", self.proxy_enable.isChecked())
        s.setValue("proxy", self.proxy.text())
        s.setValue("clipboard_watch", self.chk_clipboard.isChecked())

    # ------------------------------------------------------------ 交互

    def on_adv_toggled(self, checked):
        """展开 / 折叠高级选项。"""
        self.adv_box.setVisible(checked)
        if checked:
            self.adv_grp.setMaximumHeight(16777215)
        else:
            self.adv_grp.setMaximumHeight(self.adv_grp.sizeHint().height())

    def on_browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择保存目录")
        if d:
            self.out_dir.setText(d)

    def on_browse_cookies(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择 cookies.txt", "", "文本文件 (*.txt);;所有文件 (*)")
        if f:
            self.cookies.setText(f)

    def on_template_toggle(self):
        use_tpl = self.use_template.isChecked()
        self.template_input.setEnabled(use_tpl)
        self.template_input.setVisible(use_tpl)

    # ------------------------------------------------------------ 剪贴板监听

    def on_clipboard_toggle(self, checked):
        """开启 / 关闭剪贴板自动监听。"""
        try:
            self.clipboard.dataChanged.disconnect(self.on_clipboard_changed)
        except (TypeError, RuntimeError):
            pass  # 尚未连接过
        if checked:
            self.clipboard.dataChanged.connect(self.on_clipboard_changed)
            # 以当前内容建立基线，避免刚开启就把旧内容整段贴进来
            self._clip_last_text = self.clipboard.text().strip()
            self.append_log("剪贴板监听已开启：复制 m3u8 地址即可自动贴入")
        else:
            self.append_log("剪贴板监听已关闭")

    def on_clipboard_changed(self):
        """剪贴板内容变化 -> 识别 m3u8 并自动贴入。"""
        if self._clip_lock:
            return
        text = self.clipboard.text().strip()
        if not text or text == self._clip_last_text:
            return
        self._clip_last_text = text

        urls = extract_m3u8_urls(text)
        if not urls:
            return  # 复制的是普通文字，忽略

        # 过滤掉已自动贴入过的地址，避免重复复制同一链接反复添加
        new_urls = [u for u in urls if u.lower() not in self._clip_seen]
        if not new_urls:
            return
        self._clip_seen.update(u.lower() for u in new_urls)

        self._clip_lock = True
        try:
            self.add_tasks(new_urls)
        finally:
            self._clip_lock = False
        self.append_log(f"剪贴板自动贴入 {len(new_urls)} 条："
                        + "；".join(u.split("/")[-1] for u in new_urls[:3]))

    # ------------------------------------------------------------ 任务表格

    def ensure_naming(self):
        """首批链接：弹对话框设定连续命名规则。"""
        dlg = NamingDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return False
        tpl, start, step = dlg.get_config()
        self.naming = {"tpl": tpl, "next": start, "step": step}
        self.append_log(f"命名规则：{tpl}  起始 {start}  "
                        f"{'升序' if step > 0 else '降序'}")
        return True

    def add_tasks(self, urls):
        """
        往表格里追加任务行。

        首批链接会弹出命名对话框；之后每贴一批，按设定的模板
        自动递增 / 递减生成文件名，不再询问。
        """
        urls = [u for u in urls if u]
        if not urls:
            self.add_task_pairs([("", "")])
            return

        if self.naming is None:
            if not self.ensure_naming():
                # 取消：本批退回按 URL 猜名，下批仍会提示
                self.add_task_pairs(
                    [(u, guess_name_from_url(u)) for u in urls])
                return

        pairs = []
        for u in urls:
            name = format_name(self.naming["tpl"], self.naming["next"])
            self.naming["next"] += self.naming["step"]
            pairs.append((u, name))
        self.add_task_pairs(pairs)
        self.statusBar().showMessage(
            f"已添加 {len(urls)} 条任务，下一个文件名："
            f"{format_name(self.naming['tpl'], self.naming['next'])}")

    def add_task_pairs(self, pairs):
        """追加 (链接, 文件名) 组合到表格。"""
        self.table.blockSignals(True)
        try:
            for url, name in pairs:
                row = self.table.rowCount()
                self.table.insertRow(row)

                url_item = QTableWidgetItem(url)
                url_item.setToolTip(url)
                self.table.setItem(row, 0, url_item)

                name_item = QTableWidgetItem(name or "")
                name_item.setToolTip("留空则用视频标题；可填任意自定义名称")
                # 记录这是自动生成的默认值，用户改过就不再覆盖
                name_item.setData(Qt.UserRole, name or "")
                self.table.setItem(row, 1, name_item)

                self.table.setItem(row, 2, QTableWidgetItem("待下载"))
        finally:
            self.table.blockSignals(False)
        self.update_count()

    def on_paste_urls(self):
        """从剪贴板读取链接（每行一个）。"""
        text = QApplication.clipboard().text()
        urls = [l.strip() for l in text.splitlines()
                if l.strip() and not l.strip().startswith("#")]
        if not urls:
            QMessageBox.information(self, "提示", "剪贴板里没有可用的链接")
            return
        self.add_tasks(urls)
        self.statusBar().showMessage(f"已添加 {len(urls)} 条任务")

    def on_delete_rows(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()},
                      reverse=True)
        if not rows:
            return
        self.table.blockSignals(True)
        for r in rows:
            self.table.removeRow(r)
        self.table.blockSignals(False)
        self.update_count()

    def on_clear_rows(self):
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.blockSignals(False)
        # 等同于换一部剧：命名规则作废，下次贴首个链接会重新提示
        self.naming = None
        # 去重指纹也清空，否则第二部剧里相同的 m3u8 尾段会被漏掉
        self._clip_seen.clear()
        self._clip_last_text = ""
        self.update_count()
        self.statusBar().showMessage("已清空，贴入下一部的第一个链接可重新设置文件名")

    def on_item_changed(self, item):
        """链接变化时自动更新默认文件名（仅当用户没改过文件名时）。"""
        if item.column() != 0:
            return
        # 连续命名模式下文件名由序号生成，与链接内容无关，不随链接改写
        if self.naming is not None:
            return
        row = item.row()
        url = item.text().strip()
        name_item = self.table.item(row, 1)
        if name_item is None:
            return
        # 文件名为空，或仍是上一次自动生成的默认值时才覆盖
        old_auto = name_item.data(Qt.UserRole)
        current = name_item.text().strip()
        if current and current != (old_auto or ""):
            return
        new_name = guess_name_from_url(url) if url else ""
        self.table.blockSignals(True)
        try:
            name_item.setText(new_name)
            name_item.setData(Qt.UserRole, new_name)
        finally:
            self.table.blockSignals(False)

    def update_count(self):
        n = self.table.rowCount()
        self.count_label.setText(f"共 {n} 条任务")

    def tasks(self):
        """收集所有有效任务：(行号, 链接, 文件名)。"""
        out = []
        for r in range(self.table.rowCount()):
            u_item = self.table.item(r, 0)
            n_item = self.table.item(r, 1)
            url = u_item.text().strip() if u_item else ""
            if not url:
                continue
            name = n_item.text().strip() if n_item else ""
            out.append((r, url, name))
        return out

    def set_row_status(self, row, text, color=None):
        if row is None or row < 0 or row >= self.table.rowCount():
            return
        item = self.table.item(row, 2)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(row, 2, item)
        item.setText(text)
        item.setForeground(QBrush(QColor(color or "#222")))

    def extra_args(self):
        """通用网络参数。"""
        args = []
        if self.proxy_enable.isChecked():
            px = self.proxy.text().strip()
            if px:
                args += ["--proxy", px]
        ref = self.referer.text().strip()
        if ref:
            args += ["--referer", ref]
        ua = self.ua.text().strip()
        if ua:
            args += ["--user-agent", ua]
        ck = self.cookies.text().strip()
        if ck and os.path.isfile(ck):
            args += ["--cookies", os.path.normpath(ck)]
        return args

    # ------------------------------------------------------------ 下载

    def build_output_template(self, filename, row):
        """
        构造 -o 输出模板。

        filename 为该行用户填写的文件名：
        - 留空  -> 用 %(title)s（视频标题）
        - 否则  -> 清理成安全的 Windows 文件名
        行号只用于日志定位，不进文件名。
        """
        out_dir = self.out_dir.text().strip()
        if self.use_template.isChecked():
            tpl = self.template_input.text().strip() or "%(title)s.%(ext)s"
        else:
            raw = (filename or "").strip()
            if raw:
                base = sanitize_filename(strip_video_ext(raw))
            else:
                base = "%(title)s"
            tpl = base + ".%(ext)s"

        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            return os.path.join(out_dir, tpl)
        return tpl

    def on_start(self):
        if not self.ytdlp:
            QMessageBox.critical(self, "错误", "未找到 yt-dlp 可执行文件")
            return
        task_list = self.tasks()
        if not task_list:
            QMessageBox.warning(self, "错误", "请至少添加一条带链接的任务")
            return

        out_dir = self.out_dir.text().strip()
        if out_dir:
            try:
                os.makedirs(out_dir, exist_ok=True)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "错误", f"无法创建目录: {exc}")
                return

        # 固定用 best：m3u8 主列表里 best 即最高码率(=最高清)那一档，
        # 不需要先探测，也避免了 unknown 分辨率下 height 过滤失效的问题
        fmt_args = ["--format", "best"]

        # 录制时长
        minutes = 0
        try:
            minutes = int(self.live_minutes.text().strip() or 0)
        except ValueError:
            minutes = 0
        section_args = []
        if minutes > 0:
            h, m = divmod(minutes, 60)
            section_args = ["--download-sections", f"*0-{h}:{m:02d}:00"]

        n_frags = self.frag_n.currentData() or 1
        frag_args = ["--concurrent-fragments", str(n_frags)] if n_frags > 1 else []

        remux_args = ["--remux-video", "mp4"] if self.remux_mp4.isChecked() else []
        keep_args = ["--keep-fragments"] if self.keep_frags.isChecked() else []

        self.save_settings()
        self.log.clear()
        self.progress.setValue(0)
        self.speed_label.setText("")
        self.last_product = ""

        # 把所有待下载行重置状态
        for r, _url, _name in task_list:
            self.set_row_status(r, "待下载")

        # 队列：(行号, 链接, 文件名)
        self.queue = list(task_list)
        self.queue_total = len(self.queue)
        self.queue_index = 0
        self.queue_args = (
            fmt_args + section_args + frag_args + remux_args + keep_args
            + self.extra_args()
        )
        self._start_next()

    def _start_next(self):
        if not self.queue:
            return
        row, url, filename = self.queue.pop(0)
        self.queue_index += 1
        self.current_row = row
        tpl = self.build_output_template(filename, row)

        args = [self.ytdlp, "--newline", "--encoding", "utf-8",
                "--no-playlist", "--no-color"]
        args += self.queue_args
        args += ["--output", tpl]
        args.append(url)

        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.set_row_status(row, "下载中", "#1565c0")
        self.progress.setValue(0)
        self.speed_label.setText("")
        self.append_log(
            f"===== 任务 {self.queue_index}/{self.queue_total} =====")

        self.worker = DownloadThread(args, self)
        self.worker.line.connect(self.append_log)
        self.worker.progress.connect(self.on_progress)
        self.worker.done.connect(self.on_download_done)
        self.worker.start()

    def on_progress(self, pct, speed, eta):
        self.progress.setValue(pct)
        bits = []
        if speed:
            bits.append(speed)
        if eta and eta != "Unknown":
            bits.append(f"剩余 {eta}")
        self.speed_label.setText("   ".join(bits))

    def on_download_done(self, ok, msg, product):
        self.stop_btn.setEnabled(False)
        # done 信号是 run() 的最后几步，等线程彻底收尾再释放引用。
        # 否则 PyQt 可能在 QThread 仍在运行时销毁它，造成界面假死。
        old = self.worker
        if old is not None and old.isRunning():
            old.wait(1000)
        if product:
            self.last_product = product

        row = getattr(self, "current_row", None)
        if ok:
            self.set_row_status(row, "已完成", "#2e7d32")
        else:
            self.set_row_status(row, "失败", "#c62828")

        if self.queue:
            self.append_log(f"— {msg}，继续下一个 —")
            self.progress.setValue(0)
            self.speed_label.setText("")
            QTimer.singleShot(0, self._start_next)
            return

        # 全部完成
        self.start_btn.setEnabled(True)
        self.open_btn.setEnabled(bool(self.last_product))
        done_n = sum(1 for r, _u, _n in self.tasks()
                     if (self.table.item(r, 2) is not None
                         and self.table.item(r, 2).text() == "已完成"))
        total_n = len(self.tasks())
        if ok:
            self.progress.setValue(100)
            self.append_log(f"===== 全部完成（{done_n}/{total_n}）=====")
            QMessageBox.information(
                self, "完成",
                f"全部任务下载完成！\n成功 {done_n} / {total_n} 条\n{self.last_product}")
        else:
            self.append_log(f"===== 结束：成功 {done_n} / {total_n} =====")
            QMessageBox.warning(
                self, "结束",
                f"已结束。成功 {done_n} / {total_n} 条\n详情见日志。")

    def on_stop(self):
        if self.worker:
            self.worker.stop()
            self.append_log("已请求停止 …")

    def on_open_dir(self):
        target = self.last_product
        if target and os.path.isfile(target):
            folder = os.path.dirname(target)
        else:
            folder = self.out_dir.text().strip() or os.getcwd()
        try:
            os.startfile(folder)
        except Exception:
            QMessageBox.information(self, "目录", folder)

    def append_log(self, text):
        """往日志区追加一行（带颜色高亮）。"""
        if text.startswith("$ "):
            color = "#0a7a3f"
        else:
            color = "#222"
            up = text.upper()
            if "ERROR" in up or "失败" in text:
                color = "#c62828"
            elif "WARNING" in up:
                color = "#ef6c00"
            elif up.startswith("[FIXUPM3U8]") or up.startswith("[MERGER]"):
                color = "#1565c0"

        # 纯文本 + 字符格式：比 insertHtml 快一个数量级。
        # 不再逐行 ensureCursorVisible —— setTextCursor 已自动滚到末尾，
        # 而那次强制滚动正是批量下载时主线程卡死的重灾区。
        fmt = QTextCharFormat()
        fmt.setForeground(QBrush(QColor(color)))
        cursor = self.log.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text + "\n", fmt)
        self.log.setTextCursor(cursor)

    def closeEvent(self, event):
        self.save_settings()
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(3000)
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    font = QFont("Microsoft YaHei UI", 9)
    app.setFont(font)

    win = MainWindow()
    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()

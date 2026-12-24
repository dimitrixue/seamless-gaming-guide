"""Friendly desktop shell for the shared telemetry service and real HUD."""

import argparse
import json
import math
import os
import sys
import time
from collections import deque

from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF, QLockFile, QSize
from PyQt6.QtGui import (
    QColor,
    QPainter,
    QPen,
    QIcon,
    QFont,
    QLinearGradient,
    QPainterPath,
    QPolygonF,
    QAction,
)
from PyQt6.QtWidgets import (
    QApplication,
    QWidget,
    QFrame,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QMessageBox,
    QGraphicsDropShadowEffect,
    QScrollArea,
    QSizePolicy,
)

from core.runtime_paths import ROOT, RUNTIME
from core.launcher import URL, gateway
from core.hud_overlay import HudAppController
from core.llm_client import load_llm_config

ICON = ROOT / "assets/yinluren.ico"
PURPLE = "#6D28D9"


def blend(a, b, t):
    a, b = QColor(a), QColor(b)
    return QColor(
        *(round(x * (1 - t) + y * t) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))
    )


def label(text, size=14, color="#252740", bold=False):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setStyleSheet(
        f"color:{color};font-size:{size}px;font-weight:{650 if bold else 400};background:transparent;"
    )
    return w


def button(text, callback, style="action"):
    b = QPushButton(text)
    b.setObjectName(style)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.clicked.connect(callback)
    return b


def layout(parent, horizontal=False, margin=0, spacing=10):
    box = QHBoxLayout(parent) if horizontal else QVBoxLayout(parent)
    box.setContentsMargins(*((margin,) * 4 if isinstance(margin, int) else margin))
    box.setSpacing(spacing)
    return box


def shadow(widget):
    fx = QGraphicsDropShadowEffect(widget)
    fx.setColor(QColor(51, 70, 130, 21))
    fx.setBlurRadius(18)
    fx.setOffset(0, 4)
    widget.setGraphicsEffect(fx)


def paint_scene(p, rect, accent, scene):
    """Small landscape postcards drawn in logical coordinates at any DPI."""
    p.save()
    p.translate(rect.topLeft())
    p.scale(rect.width() / 250, rect.height() / 112)
    p.setPen(Qt.PenStyle.NoPen)

    def poly(color, *xy):
        p.setBrush(QColor(color))
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in xy]))

    def circle(x, y, r, color):
        p.setBrush(QColor(color))
        p.drawEllipse(QPointF(x, y), r, r)

    def block(x, y, w, h, color):
        p.fillRect(QRectF(x, y, w, h), QColor(color))

    sky = QLinearGradient(0, 0, 220, 105)
    sky.setColorAt(0, blend(accent, "white", 0.48))
    sky.setColorAt(1, blend(accent, "#FFF7D9", 0.83))
    p.fillRect(QRectF(0, 0, 250, 112), sky)
    deep = blend(accent, "#252250", 0.53)
    middle = blend(accent, "#605688", 0.32)
    mist = blend(accent, "white", 0.33)
    circle(181, 39, 23, "#fff7cf")
    circle(181, 39, 17, "#ffcc67")
    for x, y in [(40, 33), (125, 22), (226, 52)]:
        for dx, dy, r in [(0, 0, 6), (8, -3, 9), (18, 0, 6)]:
            circle(x + dx, y + dy, r, "#fefefe")
    poly(
        mist,
        (0, 81),
        (45, 45),
        (73, 64),
        (107, 38),
        (148, 68),
        (214, 48),
        (250, 72),
        (250, 112),
        (0, 112),
    )
    poly(
        middle, (0, 70), (60, 86), (115, 68), (163, 83), (250, 61), (250, 112), (0, 112)
    )
    if scene == "city":
        for i, height in enumerate(
            [32, 43, 27, 54, 71, 36, 49, 31, 22, 36, 48, 30, 20]
        ):
            x = 19 * i
            block(x, 97 - height, 17, height, deep)
            for y in range(101 - height, 90, 10):
                block(x + 3, y, 4, 4, "#fff1ad")
                block(x + 10, y, 4, 4, mist)
        block(83, 13, 2, 16, deep)
    elif scene == "castle":
        block(75, 61, 87, 32, deep)
        for x, y in [(68, 48), (102, 30), (143, 49)]:
            block(x, y, 24, 47, deep)
            poly(deep, (x - 4, y), (x + 12, y - 20), (x + 28, y))
            block(x + 9, y + 6, 5, 12, "#ffdc90")
        block(114, 6, 2, 14, deep)
        poly("#e96462", (116, 6), (137, 10), (116, 15))
    elif scene == "garden":
        for x, y, r, col in [
            (72, 75, 22, "#ffe299"),
            (149, 75, 32, "#ff98be"),
            (204, 83, 15, "#b6ecf1"),
        ]:
            circle(x, y, r, col)
            circle(x - r * 0.33, y - 2, 2.4, deep)
            circle(x + r * 0.33, y - 2, 2.4, deep)
            circle(x, y + 4, 2, deep)
            circle(x - r * 0.43, y - r * 0.55, r * 0.15, "#ffffff")
    else:
        for x, y in [
            (9, 62),
            (30, 38),
            (58, 60),
            (87, 51),
            (178, 57),
            (207, 29),
            (234, 49),
        ]:
            poly(deep, (x - 17, 95), (x, y), (x + 17, 95))
        block(114, 68, 35, 26, deep)
        poly(deep, (105, 69), (131, 50), (158, 69))
        block(127, 76, 9, 14, "#ffd77a")
    poly(deep, (0, 85), (75, 95), (160, 90), (250, 84), (250, 112), (0, 112))
    p.restore()


class Switch(QPushButton):
    def __init__(self, title, enabled, callback):
        super().__init__(title)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setCheckable(True)
        self.setChecked(enabled)
        self.setMinimumWidth(self.fontMetrics().horizontalAdvance(title) + 61)
        self.setFixedHeight(40)
        self.toggled.connect(callback)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QColor("#393953"))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter, self.text())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(PURPLE if self.isChecked() else "#cad1df"))
        p.drawRoundedRect(self.width() - 41, 9, 40, 22, 11, 11)
        p.setBrush(QColor("white"))
        p.drawEllipse(self.width() - (20 if self.isChecked() else 38), 12, 16, 16)


class GameCard(QPushButton):
    def __init__(self, info):
        super().__init__()
        self.title, self.details, self.accent, self.scene, self.engine = info
        self.setAccessibleName(self.title)
        self.setToolTip(self.details + "  ·  " + self.engine)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(220)
        self.selected = self.live = False
        shadow(self)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = self.width()
        box = QRectF(1, 1, w - 2, self.height() - 2)
        path = QPainterPath()
        path.addRoundedRect(box, 17, 17)
        p.setClipPath(path)
        p.fillPath(path, QColor("white"))
        paint_scene(p, QRectF(0, 0, w, 94), self.accent, self.scene)
        p.setClipping(False)
        p.setPen(
            QPen(
                QColor(
                    PURPLE
                    if self.selected
                    else "#b79af5"
                    if self.underMouse()
                    else "#e6ecf5"
                ),
                2 if self.selected else 1,
            )
        )
        p.drawPath(path)
        font = QFont("Microsoft YaHei UI")

        def text_line(txt, y, size, color, bold=False):
            font.setPixelSize(size)
            font.setBold(bold)
            p.setFont(font)
            p.setPen(QColor(color))
            p.drawText(
                15,
                y,
                p.fontMetrics().elidedText(txt, Qt.TextElideMode.ElideRight, w - 29),
            )

        text_line(self.title, 123, 16, "#24243c", True)
        text_line(self.details, 149, 12, "#606880")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(
            QColor(
                "#e6f7f5" if self.live else "#f3eeff" if self.selected else "#f3f6fb"
            )
        )
        p.drawRoundedRect(14, 171, 83, 28, 14, 14)
        text_line(
            "  ●  "
            + ("实机已连" if self.live else "陪伴中" if self.selected else "点此切换"),
            190,
            12,
            "#0D8478" if self.live else PURPLE if self.selected else "#58647c",
            True,
        )
        p.setPen(QColor(PURPLE if self.selected else "#8a90a7"))
        p.drawText(w - 33, 191, "✓" if self.selected else "→")


class Hero(QFrame):
    accent = QColor("#d9bdff")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        grad = QLinearGradient(0, h, w, 0)
        grad.setColorAt(0, QColor("#ffffff"))
        grad.setColorAt(0.48, QColor("#f5f1ff"))
        grad.setColorAt(1, blend(self.accent, "#fffaf4", 0.61))
        p.setBrush(grad)
        p.setPen(QPen(QColor("#e6e1f6"), 1))
        p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), 20, 20)
        p.translate(w - 116, 95)
        p.setPen(QPen(QColor(255, 255, 255, 205), 2, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(0, 0), 81, 81)
        p.setPen(Qt.PenStyle.NoPen)
        for x, y, r in [(-87, 28, 8), (65, -54, 11), (-65, -48, 14), (90, 19, 6)]:
            p.setBrush(QColor("#f8a92f"))
            p.drawPolygon(
                QPolygonF(
                    [
                        QPointF(
                            x
                            + math.cos(i * math.pi / 4)
                            * (r if i % 2 == 0 else r * 0.35),
                            y
                            + math.sin(i * math.pi / 4)
                            * (r if i % 2 == 0 else r * 0.35),
                        )
                        for i in range(8)
                    ]
                )
            )
        p.rotate(10)
        p.setBrush(QColor(255, 255, 255, 180))
        p.drawRoundedRect(-60, -60, 120, 120, 36, 36)
        p.drawPixmap(-50, -50, 100, 100, QIcon(str(ICON)).pixmap(256, 256))


CSS = """
QWidget {font-family:'Microsoft YaHei UI'; font-size:14px; color:#252740;}
QWidget#desktop, QScrollArea {background:#F6F8FC; border:none}
QFrame#sidebar,QFrame#panel {background:white;border:1px solid #e6ecf5;border-radius:18px}
QFrame#sidebar {border-radius:0px;border-width:0px 1px 0px 0px}
QFrame#tip {background:#F3EEFF;border-radius:16px}
QPushButton {border:0px; background:transparent; padding:0px}
QPushButton#nav {text-align:left; padding:13px 10px; border-radius:12px; color:#58647c}
QPushButton#nav:checked,QPushButton#nav:hover {background:#F3EEFF;color:#6026c9;font-weight:bold}
QPushButton#action,QPushButton#main {background:white;color:#4e3983;border:1px solid #e4def6;
 border-radius:12px;padding:11px 15px;font-weight:bold}
QPushButton#action:hover {background:#f6efff;border-color:#bba0fa}
QPushButton#main {background:#6D28D9;color:white;border-color:#6D28D9}
QPushButton#main:hover {background:#8042ea}
"""


class DesktopWindow(QWidget):
    def __init__(self, controller):
        super().__init__()
        self.controller = c = controller
        self.setObjectName("desktop")
        self.setWindowTitle("引路人 · 我的游戏库")
        self.setWindowIcon(QIcon(str(ICON)))
        self.setStyleSheet(CSS)
        self.resize(1140, 720)
        self.setMinimumSize(920, 560)
        self.cards = {}
        self.nav = []
        self.columns = 0
        self.recent = deque()
        self.local_voice = not load_llm_config().api_key
        self.tour = QTimer(self)
        self.tour.setInterval(4000)
        self.tour.timeout.connect(self.advance)
        outer = layout(self, True, 0, 0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(214)
        outer.addWidget(sidebar)
        left = layout(sidebar, False, (17, 28, 17, 24), 10)
        brand = layout(None, True)
        badge = QLabel()
        badge.setPixmap(
            self.windowIcon().pixmap(QSize(44, 44), self.devicePixelRatioF())
        )
        brand.addWidget(badge)
        brand.addWidget(label("引路人", 23, "#35235d", True))
        brand.addStretch()
        left.addLayout(brand)
        self.status = label("")
        left.addWidget(self.status)
        left.addSpacing(26)
        for i, title in enumerate(
            ["▦   我的游戏库", "⌘   陪伴状态与快捷键", "▷   四游戏换肤巡演"]
        ):
            tab = button(title, lambda _, i=i: self.page(i), "nav")
            tab.setCheckable(True)
            self.nav.append(tab)
            left.addWidget(tab)
        left.addStretch()
        tip = QFrame()
        tip.setObjectName("tip")
        tl = layout(tip, False, 14, 8)
        tl.addWidget(label("✦   正在陪伴", 13, PURPLE, True))
        self.current = label("", 14, "#392863", True)
        self.current.setWordWrap(True)
        tl.addWidget(self.current)
        self.quick = label("", 12, "#695b86")
        tl.addWidget(self.quick)
        left.addWidget(tip)
        self.network = label("", 11, "#727992")
        left.addWidget(self.network)

        content = layout(None, False, (28, 16, 28, 20), 14)
        outer.addLayout(content, 1)
        controls = layout(None, True, 0, 18)
        self.pin = Switch("常伴悬浮窗", c.always_on, c.set_always_on)
        self.capture = Switch("OBS 录屏可见", c.hud.include_in_capture, c.set_capture)
        self.voice = Switch("F1 语音陪玩", c.voice_enabled, c.set_voice_enabled)
        self.voice_state = label("", 12, "#08796f")
        for toggle in (self.pin, self.capture, self.voice):
            controls.addWidget(toggle)
        controls.addStretch()
        controls.addWidget(self.voice_state)
        content.addLayout(controls)
        self.pages = QStackedWidget()
        content.addWidget(self.pages, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        library = QWidget()
        library.setObjectName("library")
        library.setStyleSheet("QWidget#library {background:transparent}")
        scroll.setWidget(library)
        self.pages.addWidget(scroll)
        main = layout(library, False, (5, 6, 9, 10), 14)
        self.hero = Hero()
        self.hero.setMinimumHeight(245)
        shadow(self.hero)
        stage = layout(self.hero, False, (25, 22, 23, 22), 10)
        stage.addWidget(label("嗨，今天想玩哪一款？我在这儿陪你。", 15, "#69538a"))
        self.title = label("", 29, "#2c2146", True)
        stage.addWidget(self.title)
        self.tags = layout(None, True, 0, 7)
        stage.addLayout(self.tags)
        stage.addStretch()
        actions = layout(None, True, 0, 9)
        self.guide = button(
            "✦  试试看指引", lambda: self.action("progressive_guide"), "main"
        )
        self.compass = button(
            "打开收集罗盘", lambda: self.action("toggle_collectibles")
        )
        self.play = button("▶  四游戏换肤巡演", self.toggle_tour)
        for b in (self.guide, self.compass, self.play):
            actions.addWidget(b)
        actions.addStretch()
        stage.addLayout(actions)
        main.addWidget(self.hero, 2)
        heading = layout(None, True)
        heading.addWidget(label("我的游戏库", 20, "#2b2d48", True))
        heading.addStretch()
        heading.addWidget(label("点选卡片，切换悬浮窗主题", 13, "#6c728b"))
        main.addLayout(heading)
        self.grid = QGridLayout()
        self.grid.setSpacing(13)
        main.addLayout(self.grid)
        note = label(
            "提示   ·   按 F2 收起指引，按 F10 隐藏或显示悬浮窗。", 13, "#70778f"
        )
        main.addWidget(note)
        main.addStretch(1)
        catalog = c._games_catalog
        for gid in sorted(
            catalog,
            key=lambda key: (
                catalog[key]["manifest"].get("desktop", {}).get("order", 99)
            ),
        ):
            m = catalog[gid]["manifest"]
            meta = m.get("desktop", {})
            color = (
                (catalog[gid].get("ui_theme") or {})
                .get("palette", {})
                .get("accent", PURPLE)
            )
            card = GameCard(
                (
                    meta.get("title", m["display_name"].split("(")[0]),
                    meta.get("description", m["engine"]),
                    color,
                    meta.get("scene", ""),
                    m["engine"],
                )
            )
            self.cards[gid] = card
            card.clicked.connect(lambda _, gid=gid: self.choose(gid))
        self.arrange()
        self.details = self.panel("陪伴状态与快捷键")
        self.diagnostics = label("", 14, "#58647c")
        self.diagnostics.setWordWrap(True)
        self.details.addWidget(self.diagnostics)
        self.shortcuts = label("", 15)
        self.details.addWidget(self.shortcuts)
        self.details.addWidget(button("自定义快捷键", c._open_hotkey_settings))
        self.details.addStretch()
        show = self.panel("四游戏换肤巡演")
        show.addWidget(
            label(
                "每 4 秒切换一次真实悬浮窗主题。接到实机数据时自动停止。", 14, "#616780"
            )
        )
        self.route = label("", 17, PURPLE, True)
        show.addWidget(self.route)
        self.run_button = button("▶  开始巡演", self.toggle_tour, "main")
        show.addWidget(self.run_button)
        show.addWidget(button("下一款  →", self.advance))
        show.addStretch()
        self.page(0)
        c.desktop = self
        c._setup_tray()
        self.last = None
        if self.cards and not c._latest_frame:
            self.choose(next(iter(self.cards)))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(350)
        self.refresh()

    def panel(self, title):
        frame = QFrame()
        frame.setObjectName("panel")
        self.pages.addWidget(frame)
        box = layout(frame, False, 28, 17)
        box.addWidget(label(title, 24, "#322552", True))
        return box

    def attach_tray(self, tray, menu, quit_action):
        first = menu.actions()[0]
        for title, handler in [
            ("打开引路人主界面", self.restore),
            ("切换常伴悬浮窗", self.pin.click),
            ("切换 OBS 录屏可见", self.capture.click),
        ]:
            action = QAction(title, menu)
            action.triggered.connect(handler)
            menu.insertAction(first, action)
        menu.insertSeparator(first)
        tray.activated.connect(
            lambda reason: (
                self.restore()
                if reason == QSystemTrayIcon.ActivationReason.Trigger
                else None
            )
        )
        quit_action.setText("退出引路人")

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        if self.controller._tray:
            event.ignore()
            self.hide()
        else:
            self.controller.shutdown()

    def page(self, index):
        self.pages.setCurrentIndex(index)
        for i, tab in enumerate(self.nav):
            tab.setChecked(i == index)

    def arrange(self):
        columns = 4 if self.width() >= 1090 else 2
        if columns != self.columns:
            self.columns = columns
            for n, card in enumerate(self.cards.values()):
                self.grid.addWidget(card, n // columns, n % columns)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "grid"):
            self.arrange()

    def live_frame(self, gid):
        self.tour.stop()
        self.recent.append((gid, time.monotonic()))

    def choose(self, gid):
        self.tour.stop()
        self.controller.select_game(gid)
        self.refresh()

    def advance(self):
        ids = list(self.cards)
        if ids:
            gid = self.controller._active_game_id
            self.controller.select_game(
                ids[(ids.index(gid) + 1) % len(ids)] if gid in ids else ids[0]
            )
            self.refresh()

    def toggle_tour(self):
        if self.tour.isActive():
            self.tour.stop()
        elif self.cards:
            self.tour.start()
            self.advance()
        self.refresh()

    def action(self, key):
        self.controller._handle_hotkey_action(key)
        self.refresh()

    def refresh(self):
        c = self.controller
        now = time.monotonic()
        while self.recent and self.recent[0][1] < now - 2:
            self.recent.popleft()
        gid = c._active_game_id
        b = c._bindings
        live = {g for g, (stamp, _) in c._live_frames.items() if now - stamp < 5}
        hz = sum(g == gid for g, _ in self.recent) / 2
        self.network.setText(f"  127.0.0.1:17890   ·   {hz:.1f} Hz")
        voice = "本地离线语音兜底" if self.local_voice else "语音就绪"
        if not c.voice_enabled:
            voice = "已关闭"
        elif c._voice_active:
            voice = "听你说" if c._release_timer.isActive() else "回答中"
        elif c._asr_future:
            if not c._asr_future.done():
                voice = "语音准备中"
            elif c._asr_future.exception():
                voice = "本地识别不可用"
        self.voice_state.setText("●  " + voice)
        pulse = 0.5 + 0.5 * math.sin(now * 3)
        self.status.setStyleSheet(
            f"color:#08776e;background:{blend('#e6f7f5', '#d3f4ef', pulse).name()};"
            "font-size:13px;border-radius:14px;padding:6px 11px"
        )
        self.status.setText(
            "●  " + ("实机陪伴中" if gid in live else "引路人已就位 · 随时待命")
        )
        key = (
            gid,
            frozenset(live),
            self.tour.isActive(),
            c.voice_enabled,
            c.collectibles_hud.isVisible(),
            tuple(b.model_dump().values()),
            c._manual_preview,
        )
        if key == self.last or gid not in self.cards:
            return
        self.last = key
        card = self.cards[gid]
        for game, item in self.cards.items():
            item.selected = game == gid
            item.live = game in live
            item.update()
        self.hero.accent = QColor(card.accent)
        self.hero.update()
        self.current.setText(card.title)
        self.title.setText(card.title)
        self.quick.setText(
            f"{b.progressive_guide} 指引 · {b.voice_assistant} 说话"
            if c.voice_enabled
            else f"{b.progressive_guide} 指引 · 语音关闭"
        )
        self.guide.setText(f"✦  试试看指引  {b.progressive_guide}")
        self.compass.setText(
            ("收起" if c.collectibles_hud.isVisible() else "打开")
            + f"收集罗盘  {b.toggle_collectibles}"
        )
        self.play.setText(
            "Ⅱ  停止巡演" if self.tour.isActive() else "▶  四游戏换肤巡演"
        )
        self.run_button.setText(
            "Ⅱ  停止巡演" if self.tour.isActive() else "▶  开始巡演"
        )
        self.route.setText(
            "\n\n".join(
                ("●  " if k == gid else "○  ") + v.title for k, v in self.cards.items()
            )
        )
        self.voice.setText(b.voice_assistant + " 语音陪玩")
        caps = c._games_catalog[gid]["manifest"]["capabilities"]
        if c._latest_frame and c._latest_frame.capabilities:
            caps = c._latest_frame.capabilities.model_dump()
        features = [card.engine]
        if caps.get("position") and caps.get("heading"):
            features.append("3D 罗盘")
        if (ROOT / "games" / gid / "knowledge/config.json").is_file():
            features.append("防剧透知识库")
        if c.voice_enabled:
            features.append("语音陪玩")
        self.diagnostics.setText(
            f"{card.title}    ·    {URL}\n\n" + "   /   ".join(features)
        )
        self.shortcuts.setText(
            "\n\n".join(
                f"{getattr(b, k):<12}   {v}"
                for k, v in [
                    ("progressive_guide", "逐层展开提示"),
                    ("toggle_collectibles", "收集罗盘"),
                    ("voice_assistant", "按住说话"),
                    ("fade_hint", "收起提示"),
                    ("screen_analyze", "识别画面"),
                    ("quick_ask", "文字提问与纠偏"),
                    ("toggle_hud", "隐藏或显示悬浮窗"),
                ]
            )
        )
        while self.tags.count():
            widget = self.tags.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        for i, text in enumerate(
            [("实机已连" if gid in live else "样例预览")] + features
        ):
            tag = label(text)
            tag.setStyleSheet(
                "border-radius:12px;padding:5px 10px;font-size:12px;"
                + (
                    "background:#dcf6ee;color:#08776e"
                    if not i
                    else "background:white;color:#634c89"
                )
            )
            self.tags.addWidget(tag)
        self.tags.addStretch()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-voice", action="store_true")
    parser.add_argument("--include-in-capture", action="store_true")
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args()
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False):
        sys.path.append(str(ROOT))
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(QIcon(str(ICON)))
    lock = QLockFile(str(RUNTIME / "hud_overlay.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, "引路人", "引路人已经启动，请从系统托盘打开。")
        return 1
    try:
        with gateway():
            c = HudAppController(
                app,
                URL,
                auto_switch=True,
                always_on=True,
                voice_enabled=not args.no_voice,
                include_in_capture=args.include_in_capture,
            )
            window = DesktopWindow(c)
            window.show()
            c.start_background_ws()
            if args.smoke_test:

                def report():
                    (RUNTIME / "desktop-ready.json").write_text(
                        json.dumps(
                            dict(
                                pid=os.getpid(),
                                visible=window.isVisible(),
                                hud=c.hud.isVisible(),
                                cards=len(window.cards),
                                standby=c.hud.standby,
                                time=time.time(),
                            )
                        ),
                        encoding="utf8",
                    )

                QTimer.singleShot(0, report)

                def finish():
                    result = {"asr": "disabled"}
                    if c._asr_future:
                        if not c._asr_future.done():
                            QTimer.singleShot(250, finish)
                            return
                        exc = c._asr_future.exception()
                        result["asr"] = str(exc) if exc else "ready"
                    (RUNTIME / "desktop-check.json").write_text(
                        json.dumps(result), encoding="utf8"
                    )
                    c.shutdown()

                QTimer.singleShot(4000, finish)
            return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())

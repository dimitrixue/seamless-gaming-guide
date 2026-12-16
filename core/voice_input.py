"""Short, user-initiated dictation for the HUD. Audio stays in memory."""

from __future__ import annotations

import sys
import time

from PyQt6.QtCore import QObject, QProcess, QTimer, pyqtSignal

from core import voice_model


class VoiceInput(QObject):
    progress = pyqtSignal(str)
    finished = pyqtSignal(str, str)  # transcript, error

    def __init__(self, parent: QObject, *, stop_hotkey_label: str = "F2") -> None:
        super().__init__(parent)
        self._stop_hotkey_label = stop_hotkey_label
        self._source = None
        self._device = None
        self._pcm = bytearray()
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._poll)
        self._process: QProcess | None = None
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(lambda: self._fail("识别超时，请重试"))

    def set_stop_hotkey_label(self, label: str) -> None:
        cleaned = (label or "").strip()
        if cleaned:
            self._stop_hotkey_label = cleaned

    @property
    def recording(self) -> bool:
        return self._source is not None

    def start(self) -> None:
        if self.recording or self._process is not None:
            return
        if not voice_model.ready():
            self._fail("请先在项目目录运行 python -m core.voice_model 安装语音包")
            return
        try:
            from PyQt6.QtMultimedia import QAudioFormat, QAudioSource, QMediaDevices

            mic = QMediaDevices.defaultAudioInput()
            if mic.isNull():
                self._fail("未找到麦克风，请检查系统默认输入设备")
                return
            fmt = QAudioFormat()
            fmt.setChannelCount(1)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            fmt.setSampleRate(voice_model.RATE)
            if not mic.isFormatSupported(fmt):
                self._fail("麦克风不支持 16 kHz 单声道，请切换默认输入设备")
                return
            self._source = QAudioSource(mic, fmt, self)
            self._source.setBufferSize(voice_model.RATE)  # 500 ms of int16
            self._device = self._source.start()
        except (ImportError, RuntimeError, OSError):
            self._fail("无法启动录音，请检查 QtMultimedia 和麦克风权限")
            return
        if self._device is None:
            self._fail("无法打开麦克风，请检查系统麦克风权限")
            return
        self._started = time.monotonic()
        self._timer.start()
        # Load the model while the user speaks. Killing this isolated worker
        # cancels inference and releases the model's memory between requests.
        self._process = QProcess(self)
        self._process.finished.connect(self._decoded)
        self._process.errorOccurred.connect(self._process_error)
        self._process.start(sys.executable, [voice_model.__file__, "--decode"])
        self._poll()

    def _poll(self) -> None:
        if not self.recording:
            return
        elapsed = time.monotonic() - self._started
        if self._source.error().value:
            self._fail("未收到音频，请检查麦克风连接和权限")
            return
        data = bytes(self._device.readAll())
        self._pcm.extend(data)
        if elapsed > 2 and not self._pcm:
            self._fail("未收到音频，请检查麦克风连接和权限")
            return
        if elapsed >= voice_model.MAX_SECONDS or len(self._pcm) >= voice_model.MAX_BYTES:
            self.stop()
            return
        peak = _peak(data)
        level = "有声音" if peak >= voice_model.MIN_PEAK else "声音较小"
        self.progress.emit(
            f"录音中 {int(elapsed)}/{voice_model.MAX_SECONDS} 秒 · {level} · {self._stop_hotkey_label} 停止"
        )

    def stop(self) -> None:
        if not self.recording:
            return
        self._pcm.extend(self._device.readAll())
        self._release_mic()
        pcm = bytes(self._pcm[:voice_model.MAX_BYTES])
        self._pcm.clear()
        if len(pcm) < voice_model.RATE // 2 or _peak(pcm) < voice_model.MIN_PEAK:
            self._fail("没有听清，请靠近麦克风再说一次")
            return
        self.progress.emit("正在本地识别中文…")
        self._timeout.start(30000)
        self._process.write(pcm)
        self._process.closeWriteChannel()

    def _process_error(self, _error: QProcess.ProcessError) -> None:
        if self.sender() is self._process:
            self._fail("无法运行本地识别，请检查语音包")

    def _decoded(self, code: int, _status: QProcess.ExitStatus) -> None:
        if self.sender() is not self._process:
            return
        text = bytes(self._process.readAllStandardOutput()).decode("utf-8", "replace").strip()
        if code:
            self._fail("识别失败，请运行 python -m core.voice_model 检查语音包")
        elif not text:
            self._fail("没有听清，请再说一次")
        else:
            self.cancel()
            self.finished.emit(text, "")

    def _release_mic(self) -> None:
        self._timer.stop()
        if self._source is not None:
            self._source.stop()
            self._source.deleteLater()
            self._source = self._device = None

    def cancel(self) -> None:
        self._release_mic()
        self._pcm.clear()
        self._timeout.stop()
        process, self._process = self._process, None
        if process is not None:
            if process.state() != QProcess.ProcessState.NotRunning:
                process.finished.connect(process.deleteLater)
                process.kill()
            else:
                process.deleteLater()

    def _fail(self, message: str) -> None:
        self.cancel()
        self.finished.emit("", message)


def _peak(data: bytes) -> int:
    samples = memoryview(data)[:len(data) // 2 * 2].cast("h")
    return max(map(abs, samples), default=0)

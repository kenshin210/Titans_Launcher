"""Settings controls for the Shanocast Chromecast receiver."""

import shutil

from PyQt6.QtCore import QObject, QProcess, Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from Application.ui.Settings.DebugLogging import log_warning


class ShanocastReceiver(QObject):
    changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._read_output)
        self.process.started.connect(self._started)
        self.process.errorOccurred.connect(self._error)
        self.process.finished.connect(self._finished)
        self.status = "Not running."
        self.output = ""

    def start(self, interface_name):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        executable = shutil.which("shanocast")
        arguments = [interface_name]
        if executable:
            mode = "binary"
        else:
            executable = shutil.which("docker")
            if not executable:
                self.status = "Shanocast is not installed. Install it or Docker, then retry."
                log_warning(self.status)
                self.changed.emit()
                return
            arguments = [
                "run", "--rm", "--network", "host",
                "beardedtek/shanocast:latest",
                interface_name,
            ]
            mode = "docker"
        self.output = ""
        self.status = f"Starting Shanocast using {mode}..."
        self.changed.emit()
        self.process.start(executable, arguments)

    def stop(self):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self.status = "Stopping Shanocast..."
            self.changed.emit()
            self.process.terminate()

    def _read_output(self):
        text = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace")
        self.output = (self.output + text)[-4000:]

    def _started(self):
        self.status = "Shanocast is running."
        self.changed.emit()

    def _error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.status = f"Could not start Shanocast: {self.process.errorString()}"
            log_warning(self.status)
            self.changed.emit()

    def _finished(self, exit_code, exit_status):
        self._read_output()
        detail = self.output.strip() or self.process.errorString()
        if exit_status == QProcess.ExitStatus.NormalExit and exit_code == 0:
            self.status = "Shanocast stopped."
        else:
            self.status = f"Shanocast stopped unexpectedly (exit {exit_code})"
            if detail:
                self.status += f": {detail}"
            log_warning(self.status)
        self.changed.emit()


class ShanocastSettingsWidget(QWidget):
    def __init__(self, launcher):
        super().__init__()
        self.launcher = launcher
        layout = QVBoxLayout(self)
        layout.setContentsMargins(35, 35, 35, 35)
        layout.setSpacing(16)

        title = QLabel("Shanocast")
        title.setStyleSheet("color: #FFFFFF; font-size: 24px; font-weight: bold;")
        layout.addWidget(title)

        description = QLabel(
            "Turn this device into a Google Cast receiver using Shanocast. "
            "Run the receiver on the HTPC, then cast from Chrome or a Cast-enabled app."
        )
        description.setWordWrap(True)
        description.setStyleSheet("color: #BBBBBB; font-size: 15px;")
        layout.addWidget(description)

        interface_label = QLabel("Network interface")
        interface_label.setStyleSheet("color: #FFFFFF;")
        layout.addWidget(interface_label)
        self.interface = QLineEdit()
        self.interface.setPlaceholderText("for example: eth0 or wlan0")
        self.interface.setText(launcher.config.get("_shanocast_interface", ""))
        layout.addWidget(self.interface)

        if not hasattr(launcher, "_shanocast_receiver"):
            launcher._shanocast_receiver = ShanocastReceiver()
        self.receiver = launcher._shanocast_receiver
        self.receiver.changed.connect(self._receiver_changed)

        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.start_button = QPushButton("Start Shanocast")
        self.start_button.clicked.connect(self.start)
        layout.addWidget(self.start_button)
        self.stop_button = QPushButton("Stop Shanocast")
        self.stop_button.clicked.connect(self.receiver.stop)
        layout.addWidget(self.stop_button)
        layout.addStretch()
        self._receiver_changed()

    def start(self):
        interface_name = self.interface.text().strip()
        if not interface_name:
            self.status.setText("Enter the network interface Shanocast should use.")
            return
        self.launcher.config["_shanocast_interface"] = interface_name
        self.launcher.save_config_file()
        self.receiver.start(interface_name)

    def _receiver_changed(self):
        running = self.receiver.process.state() != QProcess.ProcessState.NotRunning
        self.status.setText(self.receiver.status)
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)

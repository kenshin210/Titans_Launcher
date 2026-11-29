from PyQt6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from Application.ui.Settings.tab_style import tab_widget_stylesheet
from Application.ui.Settings.module_recovery import add_settings_tab, settings_widget

ApplicationsTab = settings_widget("Application.ui.Settings.TaskManager.ApplicationsTab", "ApplicationsTab")
OverviewWidget = settings_widget("Application.ui.Settings.TaskManager.Overview", "OverviewWidget")


class TaskManagerWidget(QWidget):
    def __init__(self, launcher=None, parent=None):
        super().__init__(parent)
        self.launcher = launcher
        theme_color = launcher.get_theme_color() if launcher and hasattr(launcher, "get_theme_color") else "#DC143C"
        self.setStyleSheet("color: white;")

        root_layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(tab_widget_stylesheet(theme_color))
        root_layout.addWidget(self.tabs)

        add_settings_tab(self.tabs, "Overview", "task_overview", lambda: OverviewWidget(launcher))
        add_settings_tab(self.tabs, "Applications", "task_applications", lambda: ApplicationsTab(launcher))

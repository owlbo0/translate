"""A grid that reflows controls instead of growing past the window viewport."""
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QWidget, QGridLayout, QSizePolicy, QLayout


class ResponsiveRow(QWidget):
    def __init__(self, minimum_cell=200, max_columns=3, parent=None):
        super().__init__(parent)
        self.minimum_cell = minimum_cell
        self.max_columns = max_columns
        self.widgets = []
        self.columns = 0
        self.grid = QGridLayout(self)
        self.grid.setSizeConstraint(QLayout.SetNoConstraint)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(10)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def addWidget(self, widget, stretch=0):
        widget.setMinimumWidth(0)
        widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.widgets.append(widget)
        self.columns = 0
        self.reflow()

    def minimumSizeHint(self):
        return QSize(0, self.grid.minimumSize().height())

    def resizeEvent(self, event):
        self.reflow()
        super().resizeEvent(event)

    def reflow(self):
        columns = max(1, min(self.max_columns, (self.width() + 10) // (self.minimum_cell + 10)))
        if columns == self.columns:
            return
        self.columns = columns
        for index in range(self.max_columns):
            self.grid.setColumnStretch(index, 0)
            self.grid.setColumnMinimumWidth(index, 0)
        for widget in self.widgets:
            self.grid.removeWidget(widget)
        for index, widget in enumerate(self.widgets):
            self.grid.addWidget(widget, index // columns, index % columns)
        for index in range(columns):
            self.grid.setColumnStretch(index, 1)
        self.updateGeometry()

"""Native toolbar rows that wrap whole controls instead of clipping them."""

from tkinter import ttk


class WrappingRow(ttk.Frame):
    """Reflow on available width, font changes and Windows display scaling."""

    def __init__(self, parent, *, gap=8, **kwargs):
        super().__init__(parent, **kwargs)
        self._gap = gap
        self._items = []
        self._layout = None
        self._layout_after = None
        self.bind("<Configure>", self._schedule_layout, add="+")

    def add(self, widget):
        self._items.append(widget)
        widget.bind("<Configure>", self._schedule_layout, add="+")
        self._schedule_layout()
        return widget

    def _schedule_layout(self, _event=None):
        if self._layout_after is None:
            self._layout_after = self.after_idle(self._reflow)

    def _reflow(self):
        self._layout_after = None
        available = self.winfo_width()
        if available <= 1:
            return
        x = y = row_height = 0
        layout = []
        for widget in self._items:
            width = widget.winfo_reqwidth()
            height = widget.winfo_reqheight()
            if x and x + width > available:
                y += row_height + self._gap
                x = row_height = 0
            layout.append((x, y, width, height))
            x += width + self._gap
            row_height = max(row_height, height)
        if layout == self._layout:
            return
        self._layout = layout
        # Grid columns share widths across rows; that can push wrapped controls
        # outside the viewport. Place each native widget at its measured size.
        for widget, (x, y, width, height) in zip(self._items, layout, strict=True):
            widget.place(x=x, y=y, width=width, height=height)
        self.configure(height=y + row_height if layout else 1)

    def destroy(self):
        if self._layout_after is not None:
            self.after_cancel(self._layout_after)
            self._layout_after = None
        super().destroy()

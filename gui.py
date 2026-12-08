"""
Skynamo Toolkit - desktop GUI
=============================
A CustomTkinter front-end over the skynamo_geo core. Five sections, reached
from the navigation rail down the left:

  Customer Geolocation - geocode customer addresses and write coordinates.
  Product Images       - match local image files to products by code and upload.
  Manage Images        - view/remove the images already attached to a product.
  Reporting            - extract business data from the Reporting API into a
                         local store (a different API: OAuth2, read-only).

Each tab does its work on a background thread; the UI stays responsive and
progress is streamed back through a thread-safe queue. Tkinter widgets are only
ever touched on the main thread (via each tab's queue-poll loop).
"""

import os
import queue
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta
from tkinter import ttk, filedialog

import customtkinter as ctk

from skynamo_geo import (
    __version__, engine, image_engine, report_engine, settings,
)
from skynamo_geo.client import SkynamoClient
from skynamo_geo.dashboard import build_dashboard
from skynamo_geo.report_store import ReportStore, default_store_path
from skynamo_geo.reporting_client import ReportingClient
from skynamo_geo.reporting_config import (
    DEFAULT_REPORTING_PERIOD, PERIOD_GROUPS, REPORTING_ENTITIES,
    REPORTING_REPORT_FIELDNAMES, STATUS_RPT_EXTRACTED, STATUS_RPT_FAILED,
    STATUS_RPT_PENDING, STATUS_RPT_SKIPPED,
)
from skynamo_geo.config import (
    GEOCODE_CACHE_FILE,
    ROUTE_DEFAULT_DAY_START, ROUTE_DEFAULT_DAYS, ROUTE_DEFAULT_MAX_HOURS,
    ROUTE_DEFAULT_MAX_STOPS, ROUTE_DEFAULT_ROAD_FACTOR,
    ROUTE_DEFAULT_SERVICE_MINUTES, ROUTE_DEFAULT_SPEED_KMH,
    STATUS_RT_OUT_OF_RANGE, STATUS_RT_OVER_CAPACITY, STATUS_RT_PLANNED,
    IMAGE_FOLDER_FAILED, IMAGE_FOLDER_SUCCESS, IMAGE_SHRINK_OVER_BYTES,
    IMAGE_UPLOAD_WORKERS,
    STATUS_UPDATED, STATUS_UPDATED_LOW_CONF, STATUS_SKIPPED_HAS_COORDS,
    STATUS_SKIPPED_NO_ADDRESS, STATUS_GEOCODE_FAILED, STATUS_UPDATE_FAILED,
    STATUS_PENDING, ADDRESS_ROLES, ADDRESS_ROLE_LABELS, DEFAULT_ROLE,
    STATUS_IMG_PENDING, STATUS_IMG_UPLOADED, STATUS_IMG_NO_MATCH,
    STATUS_IMG_BAD_FORMAT, STATUS_IMG_AMBIGUOUS, STATUS_IMG_UPLOAD_FAILED,
    STATUS_ATT_LOADED, STATUS_ATT_FETCH_FAILED, STATUS_ATT_DELETED,
    STATUS_ATT_DELETE_FAILED, ATTACHED_IMAGE_REPORT_FIELDNAMES,
)
from skynamo_geo.customers import build_query, collect_custom_field_names
from skynamo_geo.products import product_code as product_code_of
from skynamo_geo.geocoder import NominatimGeocoder, GeocodeError
from skynamo_geo.geocode_cache import CachedGeocoder, GeocodeCache
from skynamo_geo.image_shrink import format_size
from skynamo_geo.route_engine import (
    RepInput, RouteOptions, build_route_plan, load_planning_data,
    resolve_place, write_report as write_route_report,
)
from skynamo_geo.route_map import build_route_html
from skynamo_geo.visit_due import parse_holidays

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# ----- Palette (slate; the ground everything is mixed against is BG) -----
BG = "#131721"            # window background
SIDEBAR = "#1a1f2b"       # navigation rail
CARD = "#1a1f2b"          # panel/card surfaces
FIELD = "#212736"         # entry/input surfaces
BORDER = "#2a3142"
ACCENT = "#6c8cff"
ACCENT_HOVER = "#5878e8"
GREEN = "#3fb37f"
GREEN_HOVER = "#349a6c"
RED = "#e06c6c"
RED_HOVER = "#c65a5a"
TEXT = "#e8eaf0"
TEXT_MUTED = "#8b93a7"
TABLE_BG = "#171b25"      # treeview surface
TABLE_HEAD = "#212736"
FONT_FAMILY = "Segoe UI"
NAV_WIDTH = 206           # the navigation rail

# Treeview row states. Mixed against TABLE_BG, not against pure black - a tint
# tuned for one ground looks muddy on another.
ROW_WARN_BG = "#332c17"   # low confidence / needs a human look
ROW_WARN_FG = "#e8bd6b"
ROW_FAIL_BG = "#33202a"   # failed
ROW_FAIL_FG = "#f09a9a"
ROW_MUTED_FG = TEXT_MUTED  # skipped - not a problem, just not acted on
ROW_OK_FG = "#7fc7a5"      # done / removed

CHECK_ON = "☑"   # ballot box with check
CHECK_OFF = "☐"  # empty ballot box

ROLE_LABELS = [ADDRESS_ROLE_LABELS[r] for r in ADDRESS_ROLES]
ROLE_BY_LABEL = {ADDRESS_ROLE_LABELS[r]: r for r in ADDRESS_ROLES}
ROLE_LABEL_BY_KEY = {r: ADDRESS_ROLE_LABELS[r] for r in ADDRESS_ROLES}

# Reporting periods, shown grouped ("Rolling - Prev30Days") so the 21 values
# stay navigable in one dropdown.
PERIOD_LABELS = [f"{group} - {period}"
                 for group, periods in PERIOD_GROUPS for period in periods]
PERIOD_BY_LABEL = {f"{group} - {period}": period
                   for group, periods in PERIOD_GROUPS for period in periods}
PERIOD_LABEL_BY_KEY = {v: k for k, v in PERIOD_BY_LABEL.items()}


# --- Moving the window to a monitor with a different scale -----------------
#
# The laptop screen here is 125% and the external monitors 100%, so moving the
# window between them makes CustomTkinter rescale every widget. Measured on
# this app: 5+ seconds, with CTk holding the window at 15% opacity, then the
# pages visibly redrawing themselves. Two things in CTk made it that slow, and
# both are switched off for the length of a rescale (App.block_/unblock_
# update_dimensions_event, which CTk calls around it, and nothing else):
#
# 1. Each scrollbar (two in every log box and scroll area) and option menu
#    ends its redraw with canvas.update_idletasks() - a layout of the WHOLE
#    window. 28 of them forced 28 complete re-layouts mid-rescale.
# 2. Every widget redraws on every resize event, and as the new layout settles
#    each widget is resized about three times: ~2,000 redraws for 715
#    widgets. While rescaling a widget only records its new size; once the
#    layout has gone quiet, each one that changed is drawn once.
_rescaling = threading.Event()
_redraw_after_rescale = {}          # id(widget) -> widget, sized but not drawn
RESCALE_QUIET_S = 0.15              # no resize events this long = settled
RESCALE_MAX_S = 5.0                 # ...or give up waiting and draw anyway
_canvas_update_idletasks = ctk.CTkCanvas.update_idletasks
_update_dimensions_event = ctk.CTkBaseClass._update_dimensions_event


def _update_idletasks_unless_rescaling(canvas):
    if not _rescaling.is_set():
        _canvas_update_idletasks(canvas)


def _update_dimensions_drawing_later(widget, event):
    if not _rescaling.is_set():
        return _update_dimensions_event(widget, event)
    # CTk's own test (it redraws only on a real change), minus the draw.
    width = widget._reverse_widget_scaling(event.width)
    height = widget._reverse_widget_scaling(event.height)
    if (round(widget._current_width) != round(width)
            or round(widget._current_height) != round(height)):
        widget._current_width = width
        widget._current_height = height
        _redraw_after_rescale[id(widget)] = widget


ctk.CTkCanvas.update_idletasks = _update_idletasks_unless_rescaling
ctk.CTkBaseClass._update_dimensions_event = _update_dimensions_drawing_later


class SidebarNav(ctk.CTkFrame):
    """A left navigation rail plus a content area.

    Exposes the slice of CTkTabview's API the app needs - add() and set() build
    and drive it, tab() is what test_gui_smoke reaches for - so swapping the tab
    strip for a rail was a change in _build_ui and nowhere else. get() is kept
    for parity with CTkTabview rather than because anything calls it.
    """

    def __init__(self, master, title="Skynamo", subtitle="Toolkit",
                 footer="", width=NAV_WIDTH):
        super().__init__(master, fg_color="transparent")
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        rail = ctk.CTkFrame(self, fg_color=SIDEBAR, corner_radius=0,
                            width=width)
        rail.grid(row=0, column=0, sticky="nsw")
        # The rail's items are PACKED, so it is pack propagation that must be
        # off; grid_propagate alone did nothing. Without this the rail sized
        # itself to its widest label - and the current item is bold, so
        # selecting "Customer Geolocation" or "Route Planning" widened the rail
        # 15px, narrowed the content area, and re-laid out the whole page.
        rail.grid_propagate(False)
        rail.pack_propagate(False)
        ctk.CTkLabel(rail, text=title, text_color=TEXT, anchor="w",
                     font=ctk.CTkFont(family=FONT_FAMILY, size=17,
                                      weight="bold")).pack(
            anchor="w", padx=20, pady=(22, 0))
        ctk.CTkLabel(rail, text=subtitle, text_color=TEXT_MUTED, anchor="w",
                     font=ctk.CTkFont(family=FONT_FAMILY, size=12)).pack(
            anchor="w", padx=20, pady=(0, 16))
        if footer:
            ctk.CTkLabel(rail, text=footer, text_color=TEXT_MUTED, anchor="w",
                         font=ctk.CTkFont(family=FONT_FAMILY, size=11)).pack(
                side="bottom", anchor="w", padx=20, pady=14)

        self._rail = rail
        self._body = ctk.CTkFrame(self, fg_color="transparent")
        self._body.grid(row=0, column=1, sticky="nsew")
        self._body.grid_columnconfigure(0, weight=1)
        self._body.grid_rowconfigure(0, weight=1)
        self._pages = {}
        self._items = {}
        self._current = None
        # Made once: a new CTkFont per click registers another scaling callback
        # every time and is never released.
        self._item_font = ctk.CTkFont(family=FONT_FAMILY, size=13)
        self._item_font_current = ctk.CTkFont(family=FONT_FAMILY, size=13,
                                              weight="bold")
        # Hidden pages stay mapped underneath (see set()), so Tab could walk
        # into a field nobody can see. Send focus back to the page on show.
        self.winfo_toplevel().bind("<FocusIn>", self._keep_focus_visible,
                                   add="+")

    def add(self, name):
        """Create a page and its nav item; returns the page frame.

        Every page lives in the same grid cell for the life of the window; the
        current one is raised above the rest. See set() for why.
        """
        page = ctk.CTkFrame(self._body, fg_color="transparent")
        page.grid(row=0, column=0, sticky="nsew")
        page.lower()
        self._pages[name] = page

        item = ctk.CTkButton(
            self._rail, text=name, anchor="w", height=38, corner_radius=8,
            fg_color="transparent", hover_color=FIELD, text_color=TEXT_MUTED,
            font=self._item_font,
            command=lambda n=name: self.set(n))
        item.pack(fill="x", padx=12, pady=2)
        self._items[name] = item

        if self._current is None:
            self.set(name)
        return page

    def tab(self, name):
        """The page frame for a name (CTkTabview compatibility)."""
        return self._pages[name]

    def get(self):
        return self._current

    def set(self, name):
        """Show a page by raising it - no layout, so it is instant.

        Showing pages with grid()/grid_remove() re-laid the whole page out on
        every switch: the content area's width depended on which page had been
        showing, so every widget on the new page was resized and redrawn -
        100-500 ms, during which the rail had already highlighted the new item
        and the old page was still on screen. Stacked pages are laid out once
        and stay laid out; raising one changes no sizes, so nothing redraws.
        """
        if name not in self._pages or name == self._current:
            return
        if self._current is not None:
            self._items[self._current].configure(
                fg_color="transparent", text_color=TEXT_MUTED,
                font=self._item_font)
        self._pages[name].tkraise()
        self._items[name].configure(
            fg_color=ACCENT, text_color="#ffffff",
            font=self._item_font_current)
        self._current = name
        focus = self.focus_get()
        if focus is not None and self._page_of(focus) not in (None, name):
            self._pages[name].focus_set()

    def _page_of(self, widget):
        """The name of the page a widget is on, or None if it is on none."""
        pages = {str(page): n for n, page in self._pages.items()}
        path = str(widget)
        for prefix, n in pages.items():
            if path == prefix or path.startswith(prefix + "."):
                return n
        return None

    def _keep_focus_visible(self, event):
        page = self._page_of(event.widget)
        if page is not None and page != self._current:
            self._pages[self._current].focus_set()


class LogPanel(ctk.CTkFrame):
    """A run log that stays collapsed until something needs reading.

    The log box occupied ~140px on every tab while nearly always empty. It is
    now behind a toggle - but a failure opens it by itself, because the reason
    an operation failed lives here and a reason nobody sees is no reason at
    all.

    insert() and see() are delegated so existing callers need no changes.
    """

    def __init__(self, parent, label="Log"):
        super().__init__(parent, fg_color="transparent")
        self.grid_columnconfigure(0, weight=1)
        self._label = label
        self._open = False
        self._lines = 0

        self._toggle = ctk.CTkButton(
            self, text=self._toggle_text(), command=self.toggle,
            height=26, width=110, corner_radius=6, anchor="w",
            fg_color="transparent", hover_color=FIELD, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11))
        self._toggle.grid(row=0, column=0, sticky="w")

        self._text = ctk.CTkTextbox(
            self, height=120, fg_color=TABLE_BG, text_color=TEXT_MUTED,
            corner_radius=8, border_width=1, border_color=BORDER,
            font=ctk.CTkFont(family="Consolas", size=12))
        self._text.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self._text.grid_remove()

    def _toggle_text(self):
        arrow = "\u25be" if self._open else "\u25b8"
        count = f" ({self._lines})" if self._lines and not self._open else ""
        return f"{arrow}  {self._label}{count}"

    def toggle(self):
        self.collapse() if self._open else self.expand()

    def expand(self):
        if not self._open:
            self._open = True
            self._text.grid()
        self._toggle.configure(text=self._toggle_text())

    def collapse(self):
        if self._open:
            self._open = False
            self._text.grid_remove()
        self._toggle.configure(text=self._toggle_text())

    # -- what callers use --------------------------------------------------

    def insert(self, index, text):
        self._text.insert(index, text)
        self._lines += text.count("\n")
        if not self._open:
            self._toggle.configure(text=self._toggle_text())

    def see(self, index):
        self._text.see(index)

    def alert(self, text=None):
        """Open the log because something failed."""
        if text is not None:
            self.insert("end", text + "\n")
            self.see("end")
        self.expand()


class App(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=BG)
        self.title("Skynamo Toolkit")
        self.geometry("1080x800")
        self.minsize(940, 680)

        # Labels that wrap to the window's width (see _wrap_to_width).
        self._wrapped_labels = []
        self._rewrap_pending = None
        self.bind("<Configure>", self._on_window_configure, add="+")
        # Monitor-change rescale bookkeeping (see block_update_dimensions_event)
        self._rescale_started = self._rescale_last_event = 0.0
        self._rescale_poll = None

        # ----- Geolocation tab state -----
        self.client = None
        self.geocoder = None       # made at Preview, after the customer check
        self.country = None
        self.customers = []
        self.omitted = []          # Plans the check left out (report only)
        self.field_vars = {}       # field name -> BooleanVar (selected?)
        self.field_role_vars = {}  # field name -> StringVar (role label)
        self.field_role_menus = {}  # field name -> CTkOptionMenu
        self.plans = []
        self.report_rows = []
        self.tree_item_to_plan = {}  # tree iid -> Plan
        self.queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None

        # ----- Route Planning tab state -----
        self.route_client = None
        self.route_instance = ""
        self.route_instance_key = ""
        self.route_data = None          # PlanningData from the last connect
        self.route_plan = None          # RoutePlan from the last Plan
        self.route_map_path = None
        self.route_rep_rows = {}        # user id -> {name, var, entry, status}
        self.route_rep_points = {}      # user id -> {address, point, note}
        self.route_queue = queue.Queue()
        self.route_cancel_event = threading.Event()
        self.route_worker = None

        # ----- Product Images tab state -----
        self.img_client = None
        self._img_key_dialog = None     # open while asking for another key
        self.products = []
        self.image_plans = []
        self.image_report_rows = []
        self.image_folder = None
        self.img_tree_item_to_plan = {}  # tree iid -> ImagePlan
        self.img_queue = queue.Queue()
        self.img_cancel_event = threading.Event()
        self.img_worker = None

        # ----- Manage Images tab state -----
        self.mgmt_product = None
        self.attached_images = []
        self.mgmt_report_rows = []
        self.mgmt_tree_item_to_img = {}  # tree iid -> AttachedImage
        self.mgmt_queue = queue.Queue()
        self.mgmt_cancel_event = threading.Event()
        self.mgmt_worker = None

        # ----- Reporting tab state -----
        self.rpt_client = None
        self.rpt_store = None
        self.extract_plans = []
        self.rpt_report_rows = []
        self.rpt_entity_vars = {}        # entity -> BooleanVar
        self.rpt_tree_item_to_plan = {}  # tree iid -> ExtractPlan
        self.rpt_queue = queue.Queue()
        self.rpt_cancel_event = threading.Event()
        self.rpt_worker = None

        # ----- Dashboards tab state -----
        self.dash_last_path = None
        self.dash_queue = queue.Queue()
        self.dash_cancel_event = threading.Event()
        self.dash_worker = None

        self._build_ui()
        self._load_saved_settings()

    # -- Moving to a monitor with a different scale -------------------------
    #
    # CTk's ScalingTracker calls these two immediately before and after it
    # rescales the window for a new monitor (and nothing else calls them).
    # They switch on the two deferrals described at the top of this file, and
    # end them once the new layout has gone quiet. The rescale itself happens
    # between the two calls; the layout it causes happens afterwards, at idle,
    # which is why the end is detected from events rather than from unblock.

    def block_update_dimensions_event(self):
        super().block_update_dimensions_event()
        _rescaling.set()
        now = time.monotonic()
        self._rescale_started = self._rescale_last_event = now

    def unblock_update_dimensions_event(self):
        super().unblock_update_dimensions_event()
        # The new layout is worked out after this returns, at idle; wait for
        # it to go quiet before drawing (see _rescale_check).
        self._rescale_last_event = time.monotonic()
        if self._rescale_poll is None:
            self._rescale_poll = self.after(50, self._rescale_check)

    def _rescale_check(self):
        self._rescale_poll = None
        if not _rescaling.is_set():
            return
        now = time.monotonic()
        if (now - self._rescale_last_event < RESCALE_QUIET_S
                and now - self._rescale_started < RESCALE_MAX_S):
            self._rescale_poll = self.after(50, self._rescale_check)
            return
        _rescaling.clear()
        pending = list(_redraw_after_rescale.values())
        _redraw_after_rescale.clear()
        for widget in pending:
            try:
                if widget.winfo_exists():
                    widget._draw(no_color_updates=True)
            except Exception:       # a widget mid-destruction: nothing to draw
                pass

    # -- UI construction --------------------------------------------------

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._style_treeview()

        self.tabview = SidebarNav(self, footer=f"v{__version__}")
        self.tabview.grid(row=0, column=0, sticky="nsew")
        self._build_geo_tab(self.tabview.add("Customer Geolocation"))
        self._build_route_tab(self.tabview.add("Route Planning"))
        self._build_image_tab(self.tabview.add("Product Images"))
        self._build_manage_tab(self.tabview.add("Manage Images"))
        self._build_reporting_tab(self.tabview.add("Reporting"))
        self._build_dashboard_tab(self.tabview.add("Dashboards"))

    def _build_geo_tab(self, parent):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        # ----- Header -----
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Skynamo Geolocation Updater",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="geocode customer addresses · preview · commit",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))

        # ----- Top: connection + mapping side by side -----
        top = ctk.CTkFrame(parent, fg_color="transparent")
        top.grid(row=1, column=0, padx=16, pady=(6, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=1)

        # Connection panel
        conn = self._card(top)
        conn.grid(row=0, column=0, padx=(0, 8), pady=0, sticky="nsew")
        self._section_title(conn, "Connection").grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")

        self.instance_entry = self._labeled_entry(conn, "Instance name", 1)
        self.skynamo_entry = self._labeled_entry(conn, "Skynamo API key", 2,
                                                 show="*")

        self.country_entry = self._labeled_entry(
            conn, "Country (2-letter, optional)", 3)

        self.remember_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(conn, text="Remember settings (never API keys)",
                        variable=self.remember_var,
                        checkbox_width=20, checkbox_height=20,
                        corner_radius=5, border_color=BORDER,
                        fg_color=ACCENT, hover_color=ACCENT_HOVER,
                        text_color=TEXT).grid(
            row=4, column=0, columnspan=2, padx=14, pady=6, sticky="w")

        self.connect_btn = self._button(
            conn, "Connect & Load Customers", self.on_connect)
        self.connect_btn.grid(row=5, column=0, columnspan=2,
                              padx=14, pady=(6, 14), sticky="ew")

        # Mapping panel
        mapping = self._card(top)
        mapping.grid(row=0, column=1, padx=(8, 0), pady=0, sticky="nsew")
        mapping.grid_rowconfigure(1, weight=1)
        mapping.grid_columnconfigure(0, weight=1)
        self._section_title(mapping, "Map address field(s)").grid(
            row=0, column=0, padx=14, pady=(12, 6), sticky="w")

        # Fixed-height container so the scrollable frame's large natural size
        # doesn't force the whole card tall (it scrolls internally instead).
        fields_container = ctk.CTkFrame(mapping, fg_color="transparent",
                                        height=104)
        fields_container.grid(row=1, column=0, padx=14, pady=4, sticky="nsew")
        fields_container.grid_propagate(False)
        fields_container.grid_rowconfigure(0, weight=1)
        fields_container.grid_columnconfigure(0, weight=1)
        self.fields_frame = ctk.CTkScrollableFrame(
            fields_container, fg_color=FIELD, corner_radius=10)
        self.fields_frame.grid(row=0, column=0, sticky="nsew")
        self._fields_placeholder()

        self.sample_label = ctk.CTkLabel(
            mapping, text="Sample address: -", anchor="w",
            wraplength=460, justify="left", text_color=TEXT_MUTED)
        self.sample_label.grid(row=2, column=0, padx=14, pady=2, sticky="ew")

        self.replace_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(mapping,
                        text="Replace coordinates that already exist",
                        variable=self.replace_var,
                        checkbox_width=20, checkbox_height=20,
                        corner_radius=5, border_color=BORDER,
                        fg_color=ACCENT, hover_color=ACCENT_HOVER,
                        text_color=TEXT).grid(
            row=3, column=0, padx=14, pady=(4, 14), sticky="w")

        # ----- Middle: action bar -----
        actions = self._card(parent)
        actions.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        self.preview_btn = self._button(
            actions, "Preview (geocode only)", self.on_preview,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.preview_btn.pack(side="left", padx=(12, 6), pady=10)
        self.write_btn = self._button(
            actions, "Write Selected to Skynamo", self.on_write,
            state="disabled", fg_color=GREEN, hover_color=GREEN_HOVER)
        self.write_btn.pack(side="left", padx=6, pady=10)
        self.cancel_btn = self._button(
            actions, "Cancel", self.on_cancel, state="disabled",
            fg_color=RED, width=90)
        self.cancel_btn.pack(side="left", padx=6, pady=10)
        self.save_btn = self._button(
            actions, "Save Report CSV", self.on_save_report,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.save_btn.pack(side="left", padx=6, pady=10)

        self.select_all_btn = self._button(
            actions, "Select all", lambda: self._set_all_includes(True),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.select_all_btn.pack(side="right", padx=(6, 12), pady=10)
        self.select_none_btn = self._button(
            actions, "Select none", lambda: self._set_all_includes(False),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.select_none_btn.pack(side="right", padx=6, pady=10)

        # ----- Results table -----
        table_frame = self._card(parent)
        table_frame.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        columns = ("include", "name", "address", "lat", "lng",
                   "precision", "status")
        self.tree = ttk.Treeview(table_frame, columns=columns,
                                 show="headings", style="Dark.Treeview",
                                 height=6)
        headings = {
            "include": ("Use", 50), "name": ("Customer", 200),
            "address": ("Address used", 280), "lat": ("Latitude", 90),
            "lng": ("Longitude", 90), "precision": ("Precision", 130),
            "status": ("Status", 150),
        }
        for col, (text, width) in headings.items():
            self.tree.heading(col, text=text)
            anchor = "center" if col in ("include", "lat", "lng") else "w"
            self.tree.column(col, width=width, anchor=anchor)
        self.tree.tag_configure("low", background=ROW_WARN_BG,
                                foreground=ROW_WARN_FG)
        self.tree.tag_configure("skip", foreground=ROW_MUTED_FG)
        self.tree.tag_configure("fail", background=ROW_FAIL_BG,
                                foreground=ROW_FAIL_FG)
        self.tree.grid(row=0, column=0, padx=(10, 0), pady=10, sticky="nsew")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical",
                                command=self.tree.yview,
                                style="Dark.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="ns")
        self.tree.bind("<Button-1>", self._on_tree_click)

        # ----- Bottom: progress + log + summary -----
        bottom = self._card(parent)
        bottom.grid(row=4, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)

        self.progress = ctk.CTkProgressBar(
            bottom, progress_color=ACCENT, fg_color=FIELD, height=8,
            corner_radius=4)
        self.progress.set(0)
        self.progress.grid(row=0, column=0, padx=14, pady=(12, 4), sticky="ew")
        self.status_label = ctk.CTkLabel(bottom, text="Ready.", anchor="w",
                                         text_color=TEXT)
        self.status_label.grid(row=1, column=0, padx=14, pady=2, sticky="ew")
        self.log = LogPanel(bottom)
        self.log.grid(row=2, column=0, padx=14, pady=(2, 12), sticky="ew")

    # -- Styled widget helpers --------------------------------------------

    def _wrap_to_width(self, label, chrome=72):
        """Keep a label's wraplength in step with the width it actually has.

        Measured from the WINDOW, deliberately - not from the label's own
        container. A card is sized by its children, so a long label inflates it
        and then reading that card back gives a width the label itself caused:
        the card grew to 1128px inside a 894px content area and the text was
        clipped by the window edge rather than wrapped.

        `chrome` covers the card's padding plus the label's own, so the value
        stays inside the card at every window size.
        """
        self._wrapped_labels.append((label, chrome))
        self.after(50, self._rewrap_labels)
        return label

    def _on_window_configure(self, event):
        """The one <Configure> handler on the window, for wrapped labels.

        A binding on the window also fires for EVERY widget inside it (the
        window is in each widget's bindtags), so the old one-binding-per-label
        ran three handlers for each of the thousands of events a page switch
        or a monitor change produces. Only the window's own size matters
        here, and the work is deferred to one pass once the burst is over.
        """
        if _rescaling.is_set():
            self._rescale_last_event = time.monotonic()
        if event.widget is not self:
            return
        if self._rewrap_pending is None:
            self._rewrap_pending = self.after(50, self._rewrap_labels)

    def _rewrap_labels(self):
        self._rewrap_pending = None
        # winfo_width() is physical pixels; a CTk widget's wraplength is in
        # logical units, which CTk then scales. On this machine's 1.25 DPI
        # display that is a 25% error, so convert before comparing.
        try:
            scaling = ctk.ScalingTracker.get_widget_scaling(self)
        except Exception:
            scaling = 1.0
        logical = self.winfo_width() / (scaling or 1.0)
        for label, chrome in self._wrapped_labels:
            width = int(max(220, logical - NAV_WIDTH - chrome))
            # Only on a real change: each configure() redraws the label.
            if abs(int(label.cget("wraplength")) - width) > 8:
                label.configure(wraplength=width)

    def _card(self, parent):
        return ctk.CTkFrame(parent, fg_color=CARD, corner_radius=12,
                            border_width=1, border_color=BORDER)

    def _section_title(self, parent, text):
        """A quiet uppercase label. The old numbered circles implied a wizard
        the app does not actually enforce."""
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        ctk.CTkLabel(frame, text=text.upper(), text_color=TEXT_MUTED,
                     anchor="w",
                     font=ctk.CTkFont(family=FONT_FAMILY, size=11,
                                      weight="bold")).pack(side="left")
        return frame

    def _entry(self, parent, show=None):
        return ctk.CTkEntry(parent, show=show, width=260, height=30,
                            corner_radius=8, fg_color=FIELD,
                            border_color=BORDER, border_width=1,
                            text_color=TEXT)

    def _button(self, parent, text, command, state="normal", width=None,
                fg_color=ACCENT, hover_color=None, kind=None):
        """A button whose weight follows the intent the caller already states.

        Callers signal intent through fg_color - FIELD for a secondary, RED for
        cancel, ACCENT/GREEN for the action of the screen - so the hierarchy is
        derived here rather than at 32 call sites. Only the primary is filled;
        a wall of equally loud buttons tells the user nothing about which one
        they came here to press.

        Colour alone cannot express every intent: a *destructive primary* (the
        Remove button on Manage Images) is red but is the point of its screen,
        so `kind` overrides the inference. Pass "danger" for that; everything
        else infers.

        Every branch sets text_color_disabled. CustomTkinter does not change a
        button's fill when it is disabled, so leaving the default grey put an
        almost invisible label on a saturated fill, and left a disabled outline
        button looking livelier than an enabled one.
        """
        kwargs = {"width": width} if width else {}
        kind = kind or ("secondary" if fg_color == FIELD
                        else "cancel" if fg_color == RED else "primary")
        if kind == "secondary":
            style = dict(fg_color="transparent", hover_color=hover_color or FIELD,
                         text_color=TEXT, text_color_disabled=TEXT_MUTED,
                         border_width=1, border_color=BORDER)
        elif kind == "cancel":
            # Deliberately not the caller's hover_color: this button's label is
            # red, a red fill underneath it would be unreadable, and CTkButton
            # has no text_color_hover to compensate.
            style = dict(fg_color="transparent", hover_color=FIELD,
                         text_color=RED, text_color_disabled=TEXT_MUTED,
                         border_width=1, border_color=BORDER)
        elif kind == "danger":
            style = dict(fg_color=RED, hover_color=RED_HOVER,
                         text_color="#ffffff", text_color_disabled=BG,
                         border_width=0)
        else:
            style = dict(fg_color=fg_color,
                         hover_color=hover_color or ACCENT_HOVER,
                         text_color="#ffffff", text_color_disabled=BG,
                         border_width=0)
        return ctk.CTkButton(parent, text=text, command=command, state=state,
                             height=34, corner_radius=8,
                             font=ctk.CTkFont(family=FONT_FAMILY, size=13,
                                              weight="bold"),
                             **style, **kwargs)

    def _labeled_entry(self, parent, label, row, show=None):
        ctk.CTkLabel(parent, text=label, anchor="w", text_color=TEXT).grid(
            row=row, column=0, padx=(14, 6), pady=4, sticky="w")
        entry = self._entry(parent, show=show)
        entry.grid(row=row, column=1, padx=(0, 14), pady=4, sticky="ew")
        parent.grid_columnconfigure(1, weight=1)
        return entry

    def _style_treeview(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Dark.Treeview", background=TABLE_BG,
                        fieldbackground=TABLE_BG, foreground=TEXT,
                        borderwidth=0, rowheight=30,
                        font=(FONT_FAMILY, 10))
        # Drop clam's light outer border - keep only the tree area.
        style.layout("Dark.Treeview",
                     [("Dark.Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Dark.Treeview.Heading", background=TABLE_HEAD,
                        foreground=TEXT_MUTED, relief="flat", padding=(10, 8),
                        borderwidth=0, font=(FONT_FAMILY, 9, "bold"))
        style.map("Dark.Treeview",
                  background=[("selected", ACCENT)],
                  foreground=[("selected", "#ffffff")])
        style.map("Dark.Treeview.Heading",
                  background=[("active", BORDER)])
        style.configure("Dark.Vertical.TScrollbar", background=FIELD,
                        troughcolor=TABLE_BG, borderwidth=0,
                        arrowcolor=TEXT_MUTED)
        style.map("Dark.Vertical.TScrollbar",
                  background=[("active", BORDER)])

    def _fields_placeholder(self):
        for child in self.fields_frame.winfo_children():
            child.destroy()
        ctk.CTkLabel(self.fields_frame,
                     text="Connect & load customers to list fields.",
                     text_color=TEXT_MUTED).pack(anchor="w", padx=8, pady=8)

    # -- Logging / status -------------------------------------------------

    def log_line(self, text):
        self.log.insert("end", text + "\n")
        self.log.see("end")

    def set_status(self, text):
        self.status_label.configure(text=text)

    # -- Settings persistence --------------------------------------------

    def _load_saved_settings(self):
        # The instance name is never remembered - like the keys, it is typed
        # each session. Remove any an older version saved, first (this also
        # purges the keyring entry that was stored under it; never raises).
        settings.scrub_instance_names()
        cfg = settings.load_config()
        if cfg.get("country"):
            self.country_entry.insert(0, cfg["country"])
        self.replace_var.set(bool(cfg.get("replace_existing", False)))
        self.img_replace_var.set(bool(cfg.get("image_replace_existing", False)))
        self.img_move_var.set(bool(cfg.get("image_move_processed", False)))
        self.img_shrink_var.set(bool(cfg.get("image_shrink_large", True)))
        self._saved_fields = cfg.get("address_fields", [])
        self._saved_roles = cfg.get("field_roles", {}) or {}
        # Reporting tab: period + entity selection (never credentials).
        saved_period = cfg.get("reporting_period")
        if saved_period in PERIOD_LABEL_BY_KEY:
            self.rpt_period_var.set(PERIOD_LABEL_BY_KEY[saved_period])
        saved_entities = cfg.get("reporting_entities")
        if saved_entities:
            for name, var in self.rpt_entity_vars.items():
                var.set(name in saved_entities)
        self._load_route_settings(cfg)
        # API keys are never remembered; purge any an older version stored.
        settings.purge_saved_credentials()

    def _persist_settings(self):
        if not self.remember_var.get():
            return
        field_roles = self._field_roles()
        cfg = settings.load_config()  # merge, so image-tab keys aren't clobbered
        cfg.update({
            "country": self.country_entry.get().strip().upper(),
            "replace_existing": self.replace_var.get(),
            "address_fields": [name for name, _role in field_roles],
            "field_roles": {name: role for name, role in field_roles},
        })
        settings.save_config(cfg)
        # API keys and the instance name are deliberately not persisted.

    # -- Worker plumbing --------------------------------------------------

    def _start_worker(self, target):
        self.cancel_event.clear()
        self._set_busy(True)
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()
        self.after(100, self._poll_queue)

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "progress":
                    self._on_progress(payload)
                elif kind == "log":
                    self.log_line(payload)
                elif kind == "status":
                    self.set_status(payload)
                elif kind == "done":
                    payload()  # a callable that updates UI on main thread
                    self._set_busy(False)
                    return
                elif kind == "error":
                    self.log.alert(f"ERROR: {payload}")
                    self.set_status("Error - see log.")
                    self._set_busy(False)
                    return
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _on_progress(self, ev):
        if ev["total"]:
            self.progress.set(ev["index"] / ev["total"])
        self.set_status(f"{ev['phase'].title()} {ev['index']}/{ev['total']}: "
                        f"{ev['name']}")

    def _set_busy(self, busy):
        self.cancel_btn.configure(state="normal" if busy else "disabled")
        for btn in (self.connect_btn, self.preview_btn, self.write_btn,
                    self.save_btn, self.select_all_btn, self.select_none_btn):
            btn.configure(state="disabled" if busy else btn.cget("state"))
        if not busy:
            # Re-enable based on current state
            self.connect_btn.configure(state="normal")
            if self.customers:
                self.preview_btn.configure(state="normal")
            if self.plans:
                self.write_btn.configure(state="normal")
                self.select_all_btn.configure(state="normal")
                self.select_none_btn.configure(state="normal")
            if self.report_rows:
                self.save_btn.configure(state="normal")

    # -- Step 1: connect & load ------------------------------------------

    def on_connect(self):
        instance = self.instance_entry.get().strip()
        skynamo_key = self.skynamo_entry.get().strip()
        country = self.country_entry.get().strip().upper()
        if not (instance and skynamo_key):
            self.set_status("Enter instance name and Skynamo key first.")
            return
        if country and len(country) != 2:
            self.set_status("Country must be a 2-letter code (e.g. ZA) or blank.")
            return
        self.country = country or None
        self.log_line(f"Connecting to '{instance}'...")

        def work():
            try:
                client = SkynamoClient(instance, skynamo_key)
                ok, message = client.test_connection()
                if not ok:
                    self.queue.put(("error", message))
                    return
                self.queue.put(("log", "Skynamo credentials OK."))
                # OpenStreetMap is not contacted here: only Preview needs it,
                # and only once the customer check has run.
                self.queue.put(("status", "Fetching customers..."))
                customers = client.fetch_all_customers(
                    on_page=lambda n, total: self.queue.put((
                        "status", f"Fetched {n}"
                        f"{f' of {total}' if total else ''} customers...")))

                def finish():
                    self.client = client
                    self.customers = customers
                    self.log_line(f"Loaded {len(customers)} customers.")
                    self._populate_fields()
                    self.set_status(f"Loaded {len(customers)} customers. "
                                    f"Map fields, then Preview.")
                    self._persist_settings()
                self.queue.put(("done", finish))
            except Exception as exc:
                self.queue.put(("error", str(exc)))

        self._start_worker(work)

    def _populate_fields(self):
        for child in self.fields_frame.winfo_children():
            child.destroy()
        self.field_vars = {}
        self.field_role_vars = {}
        self.field_role_menus = {}
        names = collect_custom_field_names(self.customers)
        if not names:
            ctk.CTkLabel(self.fields_frame,
                         text="No custom fields found on customers.",
                         text_color=TEXT_MUTED).pack(anchor="w", padx=8,
                                                     pady=8)
            return
        saved = set(getattr(self, "_saved_fields", []) or [])
        saved_roles = getattr(self, "_saved_roles", {}) or {}
        self.fields_frame.grid_columnconfigure(0, weight=1)
        for row, name in enumerate(names):
            var = ctk.BooleanVar(value=name in saved)
            var.trace_add("write", lambda *_: self._update_sample())
            ctk.CTkCheckBox(self.fields_frame, text=name, variable=var,
                            checkbox_width=18, checkbox_height=18,
                            corner_radius=4, border_color=BORDER,
                            fg_color=ACCENT, hover_color=ACCENT_HOVER,
                            text_color=TEXT).grid(
                row=row, column=0, sticky="w", padx=(8, 6), pady=3)

            role_key = saved_roles.get(name, DEFAULT_ROLE)
            role_var = ctk.StringVar(
                value=ROLE_LABEL_BY_KEY.get(role_key,
                                            ROLE_LABEL_BY_KEY[DEFAULT_ROLE]))
            role_var.trace_add("write", lambda *_: self._update_sample())
            menu = ctk.CTkOptionMenu(
                self.fields_frame, values=ROLE_LABELS, variable=role_var,
                width=150, height=26, corner_radius=8, fg_color=FIELD,
                button_color=BORDER, button_hover_color=ACCENT,
                text_color=TEXT, dropdown_fg_color=CARD,
                dropdown_text_color=TEXT, dropdown_hover_color=BORDER)
            menu.grid(row=row, column=1, sticky="e", padx=(6, 8), pady=3)
            self.field_vars[name] = var
            self.field_role_vars[name] = role_var
            self.field_role_menus[name] = menu
        self._update_sample()

    def _field_roles(self):
        """Ordered [(field_name, role_key)] for the ticked fields."""
        result = []
        for name, var in self.field_vars.items():
            if var.get():
                label = self.field_role_vars[name].get()
                result.append((name, ROLE_BY_LABEL.get(label, DEFAULT_ROLE)))
        return result

    def _update_sample(self):
        field_roles = self._field_roles()
        if not field_roles:
            self.sample_label.configure(text="Sample address: -")
            return
        sample = next((build_query(c, field_roles).text for c in self.customers
                       if build_query(c, field_roles).text), None)
        self.sample_label.configure(
            text=f"Sample address: {sample or '(no customer has these fields filled)'}")

    # -- Step 2: preview (geocode only) ----------------------------------

    def on_preview(self):
        field_roles = self._field_roles()
        if not field_roles:
            self.set_status("Select at least one address field.")
            return
        replace = self.replace_var.get()
        country = self.country
        customers = self.customers
        self.plans = []
        self.omitted = []
        self.report_rows = []
        self.save_btn.configure(state="disabled")
        self._clear_tree()
        labels = [f"{name} ({ROLE_LABEL_BY_KEY[role]})"
                  for name, role in field_roles]
        self.log_line("Address fields: " + ", ".join(labels))
        self._persist_settings()

        def work():
            try:
                # 1. Check every customer first - no network. Nothing reaches
                #    the geocoder until this has finished.
                checked = engine.verify_customers(
                    customers, field_roles, replace_existing=replace,
                    on_progress=lambda ev: self.queue.put(("progress", ev)),
                    should_cancel=self.cancel_event.is_set)
                if checked.cancelled:
                    self.queue.put(("error", "Cancelled during the customer "
                                             "check - nothing was geocoded."))
                    return
                self.queue.put(("log", checked.summary()))
                plans = []
                cache_note = ""
                if checked.to_geocode:
                    # 2. Only now contact OpenStreetMap - through the lookup
                    #    cache, which saves every answer as it arrives.
                    if self.geocoder is None:
                        cache = GeocodeCache(
                            settings.data_file(GEOCODE_CACHE_FILE))
                        if cache.error:
                            self.queue.put(("log", f"Lookup cache unavailable "
                                                   f"({cache.error}) - this "
                                                   f"run is not saved."))
                        self.geocoder = CachedGeocoder(NominatimGeocoder(),
                                                       cache)
                    self.geocoder.reset_counts()
                    self.queue.put(("status", "Checking OpenStreetMap..."))
                    self.geocoder.validate(country=country)
                    self.queue.put(("log", f"Geocoding "
                                           f"{len(checked.to_geocode):,} "
                                           f"customers via OpenStreetMap..."))
                    plans = engine.geocode_customers(
                        self.geocoder, checked, country=country,
                        on_progress=lambda ev: self.queue.put(("progress", ev)),
                        should_cancel=self.cancel_event.is_set)
                    g = self.geocoder
                    cache_note = (f"{g.hits:,} answered from the lookup cache "
                                  f"on this PC, {g.lookups:,} looked up.")
                    if len(plans) < len(checked.to_geocode):
                        cache_note += (
                            f" Stopped after {len(plans):,} of "
                            f"{len(checked.to_geocode):,} - every answer so "
                            f"far is saved, so Preview again to carry on "
                            f"from here.")

                def finish():
                    self.plans = plans
                    self.omitted = checked.omitted
                    if cache_note:
                        self.log_line(cache_note)
                    self._populate_tree(plans)      # left-out rows: CSV only
                    counts = engine.summarize(checked.omitted + plans)
                    self.set_status(self._summary_text(
                        counts, preview=True))
                    if plans:
                        self.log_line("Preview complete. Review rows, then "
                                      "'Write Selected to Skynamo'.")
                    else:
                        self.log_line("Nothing to geocode - every customer "
                                      "was left out by the check. Save the "
                                      "report to see why.")
                    self.save_btn.configure(state="normal")
                self.queue.put(("done", finish))
            except GeocodeError as exc:
                self.queue.put(("error", str(exc)))
            except Exception as exc:
                self.queue.put(("error", str(exc)))

        self._start_worker(work)

    # -- Step 3: write to Skynamo ----------------------------------------

    def on_write(self):
        to_write = [p for p in self.plans if p.include and p.writable]
        if not to_write:
            self.set_status("No rows selected to write.")
            return
        self.log_line(f"Writing {len(to_write)} locations to Skynamo...")

        def work():
            try:
                report_rows = engine.write_locations(
                    self.client, self.plans,
                    on_progress=lambda ev: self.queue.put(("progress", ev)),
                    should_cancel=self.cancel_event.is_set)

                def finish():
                    self.report_rows = ([p.to_report_row() for p in self.omitted]
                                        + report_rows)
                    self._refresh_tree_statuses()
                    counts = engine.summarize(self.omitted + self.plans)
                    self.set_status(self._summary_text(counts, preview=False))
                    self.log_line("Write complete. Save the report if needed.")
                    self.save_btn.configure(state="normal")
                self.queue.put(("done", finish))
            except Exception as exc:
                self.queue.put(("error", str(exc)))

        self._start_worker(work)

    def on_cancel(self):
        self.cancel_event.set()
        self.set_status("Cancelling...")
        self.log_line("Cancel requested - stopping after current item.")

    # -- Step 4: save report ---------------------------------------------

    def on_save_report(self):
        rows = self.report_rows or [p.to_report_row()
                                    for p in self.omitted + self.plans]
        if not rows:
            self.set_status("Nothing to save yet.")
            return
        default = (f"geolocation_report_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=default,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        engine.write_report(rows, path)
        self.log_line(f"Report saved to: {path}")
        self.set_status(f"Report saved to {path}")

    # -- Tree helpers -----------------------------------------------------

    def _clear_tree(self):
        self.tree.delete(*self.tree.get_children())
        self.tree_item_to_plan = {}

    def _row_tag(self, plan):
        if plan.status in (STATUS_SKIPPED_HAS_COORDS, STATUS_SKIPPED_NO_ADDRESS):
            return "skip"
        if plan.status in (STATUS_GEOCODE_FAILED, STATUS_UPDATE_FAILED):
            return "fail"
        if plan.low_confidence:
            return "low"
        return ""

    def _plan_values(self, plan):
        check = CHECK_ON if (plan.include and plan.writable) else CHECK_OFF
        if not plan.writable:
            check = ""  # nothing to write for skips/failures
        lat = f"{plan.lat:.6f}" if plan.result else ""
        lng = f"{plan.lng:.6f}" if plan.result else ""
        return (check, plan.name, plan.address, lat, lng,
                plan.precision, plan.status)

    def _populate_tree(self, plans):
        self._clear_tree()
        for plan in plans:
            tag = self._row_tag(plan)
            iid = self.tree.insert("", "end", values=self._plan_values(plan),
                                   tags=(tag,) if tag else ())
            self.tree_item_to_plan[iid] = plan

    def _refresh_tree_statuses(self):
        for iid, plan in self.tree_item_to_plan.items():
            tag = self._row_tag(plan)
            self.tree.item(iid, values=self._plan_values(plan),
                           tags=(tag,) if tag else ())

    def _on_tree_click(self, event):
        if self.tree.identify("region", event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":  # only the Use column
            return
        iid = self.tree.identify_row(event.y)
        plan = self.tree_item_to_plan.get(iid)
        if not plan or not plan.writable:
            return
        plan.include = not plan.include
        self.tree.set(iid, "include",
                      CHECK_ON if plan.include else CHECK_OFF)

    def _set_all_includes(self, value):
        for iid, plan in self.tree_item_to_plan.items():
            if plan.writable:
                plan.include = value
                self.tree.set(iid, "include",
                              CHECK_ON if value else CHECK_OFF)

    def _summary_text(self, counts, preview):
        parts = [
            f"precise={counts.get(STATUS_UPDATED, 0) + (counts.get(STATUS_PENDING, 0) if preview else 0)}",
            f"low-conf={counts.get(STATUS_UPDATED_LOW_CONF, 0)}",
            f"has-coords={counts.get(STATUS_SKIPPED_HAS_COORDS, 0)}",
            f"no-address={counts.get(STATUS_SKIPPED_NO_ADDRESS, 0)}",
            f"geocode-fail={counts.get(STATUS_GEOCODE_FAILED, 0)}",
        ]
        if not preview:
            parts.append(f"write-fail={counts.get(STATUS_UPDATE_FAILED, 0)}")
        label = "Preview" if preview else "Done"
        return f"{label}:  " + "   ".join(parts)

    # ====================================================================
    # Product Images tab
    # ====================================================================

    # =====================================================================
    # Route Planning
    # =====================================================================

    def _build_route_tab(self, parent):
        # Setup and Results are two views of one page, not one tall stack: the
        # stack left the results table zero rows tall at the minimum window
        # size, and results are what the page is for.
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Route Planning",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="who is due · which day · in what order",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))
        self.route_view = ctk.CTkSegmentedButton(
            header, values=["Setup", "Results"], command=self._route_show,
            fg_color=FIELD, selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER, unselected_color=FIELD,
            unselected_hover_color=BORDER, text_color=TEXT,
            font=ctk.CTkFont(size=12, weight="bold"))
        self.route_view.pack(side="right")

        body = ctk.CTkFrame(parent, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # ================= Setup view =================
        setup = ctk.CTkFrame(body, fg_color="transparent")
        setup.grid(row=0, column=0, sticky="nsew")
        setup.grid_columnconfigure(0, weight=1)
        setup.grid_rowconfigure(1, weight=1)
        self.route_setup_view = setup

        top = ctk.CTkFrame(setup, fg_color="transparent")
        top.grid(row=0, column=0, padx=16, pady=(6, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=2)

        conn = self._card(top)
        conn.grid(row=0, column=0, padx=(0, 8), sticky="nsew")
        conn.grid_columnconfigure(0, weight=1)
        self._section_title(conn, "Connection").grid(
            row=0, column=0, padx=14, pady=(12, 6), sticky="w")
        for r, (text, attr, show) in enumerate((
                ("Instance name", "route_instance_entry", None),
                ("Skynamo API key", "route_key_entry", "*")), start=1):
            box = ctk.CTkFrame(conn, fg_color="transparent")
            box.grid(row=r, column=0, padx=14, pady=(0, 6), sticky="ew")
            box.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(box, text=text, anchor="w", text_color=TEXT_MUTED,
                         font=ctk.CTkFont(size=12)).grid(row=0, column=0,
                                                         sticky="w")
            entry = ctk.CTkEntry(box, show=show, height=30, corner_radius=8,
                                 fg_color=FIELD, border_color=BORDER,
                                 border_width=1, text_color=TEXT)
            entry.grid(row=1, column=0, sticky="ew")
            setattr(self, attr, entry)
        self.route_connect_btn = self._button(
            conn, "Connect", self.on_route_connect)
        self.route_connect_btn.grid(row=3, column=0, padx=14, pady=(6, 14),
                                    sticky="ew")

        week = self._card(top)
        week.grid(row=0, column=1, padx=(8, 0), sticky="nsew")
        for col in range(4):
            week.grid_columnconfigure(col, weight=1, uniform="wk")
        self._section_title(week, "Week and limits").grid(
            row=0, column=0, columnspan=4, padx=14, pady=(12, 4), sticky="w")
        fields = [
            ("Week of", "route_start_entry"),
            ("Working days", "route_days_entry"),
            ("Day starts", "route_daystart_entry"),
            ("Max hours", "route_hours_entry"),
            ("Max stops", "route_stops_entry"),
            ("Minutes on site", "route_service_entry"),
            ("Speed km/h", "route_speed_entry"),
            ("Road factor", "route_road_entry"),
        ]
        for i, (text, attr) in enumerate(fields):
            box = ctk.CTkFrame(week, fg_color="transparent")
            box.grid(row=1 + i // 4, column=i % 4,
                     padx=(14 if i % 4 == 0 else 4, 14 if i % 4 == 3 else 4),
                     pady=(0, 6), sticky="ew")
            box.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(box, text=text, anchor="w", text_color=TEXT_MUTED,
                         font=ctk.CTkFont(size=12)).grid(row=0, column=0,
                                                         sticky="w")
            entry = ctk.CTkEntry(box, height=30, corner_radius=8,
                                 fg_color=FIELD, border_color=BORDER,
                                 border_width=1, text_color=TEXT)
            entry.grid(row=1, column=0, sticky="ew")
            setattr(self, attr, entry)

        days_row = ctk.CTkFrame(week, fg_color="transparent")
        days_row.grid(row=3, column=0, columnspan=4, padx=14, pady=(2, 2),
                      sticky="w")
        self.route_weekday_vars = []
        for i, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat",
                                  "Sun")):
            var = ctk.BooleanVar(value=i < 5)
            ctk.CTkCheckBox(days_row, text=name, variable=var, width=54,
                            checkbox_width=16, checkbox_height=16,
                            corner_radius=4, border_color=BORDER,
                            fg_color=ACCENT, hover_color=ACCENT_HOVER,
                            text_color=TEXT,
                            font=ctk.CTkFont(size=12)).pack(side="left")
            self.route_weekday_vars.append(var)

        hol = ctk.CTkFrame(week, fg_color="transparent")
        hol.grid(row=4, column=0, columnspan=4, padx=14, pady=(4, 2),
                 sticky="ew")
        hol.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(hol, text="Holidays", text_color=TEXT_MUTED,
                     font=ctk.CTkFont(size=12)).grid(row=0, column=0,
                                                     padx=(0, 8), sticky="w")
        self.route_holidays_entry = ctk.CTkEntry(
            hol, height=28, corner_radius=8, fg_color=FIELD,
            border_color=BORDER, border_width=1, text_color=TEXT,
            placeholder_text="2026-12-25, 2026-12-26")
        self.route_holidays_entry.grid(row=0, column=1, sticky="ew")

        self.route_anyrep_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            week, text="A visit by any rep counts towards the frequency",
            variable=self.route_anyrep_var, checkbox_width=16,
            checkbox_height=16, corner_radius=4, border_color=BORDER,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=TEXT,
            font=ctk.CTkFont(size=12)).grid(
            row=5, column=0, columnspan=4, padx=14, pady=(4, 12), sticky="w")

        # defaults; saved settings overwrite them in _load_saved_settings
        self.route_start_entry.insert(0, self._next_monday().isoformat())
        for entry, value in (
                (self.route_days_entry, ROUTE_DEFAULT_DAYS),
                (self.route_daystart_entry, ROUTE_DEFAULT_DAY_START),
                (self.route_hours_entry, ROUTE_DEFAULT_MAX_HOURS),
                (self.route_stops_entry, ROUTE_DEFAULT_MAX_STOPS),
                (self.route_service_entry, ROUTE_DEFAULT_SERVICE_MINUTES),
                (self.route_speed_entry, ROUTE_DEFAULT_SPEED_KMH),
                (self.route_road_entry, ROUTE_DEFAULT_ROAD_FACTOR)):
            entry.insert(0, str(value))

        reps = self._card(setup)
        reps.grid(row=1, column=0, padx=16, pady=6, sticky="nsew")
        reps.grid_columnconfigure(0, weight=1)
        reps.grid_rowconfigure(1, weight=1)
        title_row = ctk.CTkFrame(reps, fg_color="transparent")
        title_row.grid(row=0, column=0, padx=14, pady=(12, 4), sticky="ew")
        self._section_title(title_row, "Reps and where their day starts").pack(
            side="left")
        ctk.CTkLabel(title_row,
                     text="an address, or lat,lng · used as start and end",
                     text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).pack(
            side="left", padx=(10, 0))
        # Fixed height: a scrollable frame's natural size would otherwise force
        # the page tall (the same fix as the Geolocation field list).
        holder = ctk.CTkFrame(reps, fg_color="transparent", height=150)
        holder.grid(row=1, column=0, padx=14, pady=(0, 12), sticky="new")
        holder.grid_propagate(False)
        holder.grid_rowconfigure(0, weight=1)
        holder.grid_columnconfigure(0, weight=1)
        self.route_reps_frame = ctk.CTkScrollableFrame(
            holder, fg_color=FIELD, corner_radius=10)
        self.route_reps_frame.grid(row=0, column=0, sticky="nsew")
        self.route_reps_frame.grid_columnconfigure(2, weight=1)
        self._route_reps_placeholder()

        # ================= Results view =================
        results = self._card(body)
        results.grid(row=0, column=0, padx=16, pady=6, sticky="nsew")
        results.grid_rowconfigure(0, weight=1)
        results.grid_columnconfigure(0, weight=1)
        self.route_results_view = results
        columns = ("rep", "day", "seq", "customer", "arrive", "leave", "km",
                   "status", "notes")
        self.route_tree = ttk.Treeview(results, columns=columns,
                                       show="headings", style="Dark.Treeview")
        for col, (text, width) in {
                "rep": ("Rep", 110), "day": ("Day", 90), "seq": ("#", 34),
                "customer": ("Customer", 170), "arrive": ("Arrive", 56),
                "leave": ("Leave", 56), "km": ("km", 46),
                "status": ("Status", 104), "notes": ("Notes", 200)}.items():
            self.route_tree.heading(col, text=text)
            self.route_tree.column(
                col, width=width, minwidth=34,
                anchor="center" if col in ("seq", "arrive", "leave", "km")
                else "w")
        self.route_tree.tag_configure("low", background=ROW_WARN_BG,
                                      foreground=ROW_WARN_FG)
        self.route_tree.tag_configure("skip", foreground=ROW_MUTED_FG)
        self.route_tree.grid(row=0, column=0, padx=(10, 0), pady=10,
                             sticky="nsew")
        yscroll = ttk.Scrollbar(results, orient="vertical",
                                command=self.route_tree.yview,
                                style="Dark.Vertical.TScrollbar")
        self.route_tree.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="ns")
        results.grid_remove()

        # ================= Shared: actions + status =================
        actions = self._card(parent)
        actions.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        self.route_plan_btn = self._button(
            actions, "Plan routes", self.on_route_plan, state="disabled",
            fg_color=GREEN, hover_color=GREEN_HOVER)
        self.route_plan_btn.pack(side="left", padx=(12, 6), pady=10)
        self.route_cancel_btn = self._button(
            actions, "Cancel", self.on_route_cancel, state="disabled",
            fg_color=RED, width=90)
        self.route_cancel_btn.pack(side="left", padx=6, pady=10)
        self.route_map_btn = self._button(
            actions, "Save map & itinerary", self.on_route_save_map,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.route_map_btn.pack(side="left", padx=6, pady=10)
        self.route_csv_btn = self._button(
            actions, "Save CSV", self.on_route_save_csv, state="disabled",
            fg_color=FIELD, hover_color=BORDER, width=100)
        self.route_csv_btn.pack(side="left", padx=6, pady=10)
        self.route_open_btn = self._button(
            actions, "Open map", self.on_route_open_map, state="disabled",
            fg_color=FIELD, hover_color=BORDER, width=100)
        self.route_open_btn.pack(side="right", padx=(6, 12), pady=10)

        bottom = self._card(parent)
        bottom.grid(row=3, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.route_progress = ctk.CTkProgressBar(
            bottom, progress_color=ACCENT, fg_color=FIELD, height=8,
            corner_radius=4)
        self.route_progress.set(0)
        self.route_progress.grid(row=0, column=0, padx=14, pady=(12, 4),
                                 sticky="ew")
        self.route_status_label = self._wrap_to_width(ctk.CTkLabel(
            bottom, text="Connect to load reps, visit frequencies and history.",
            anchor="w", wraplength=980, justify="left", text_color=TEXT))
        self.route_status_label.grid(row=1, column=0, padx=14, pady=2,
                                     sticky="ew")
        self.route_log = LogPanel(bottom)
        self.route_log.grid(row=2, column=0, padx=14, pady=(2, 12), sticky="ew")

        self.route_view.set("Setup")

    def _route_show(self, view):
        """Switch between the Setup and Results views."""
        show, hide = ((self.route_results_view, self.route_setup_view)
                      if view == "Results"
                      else (self.route_setup_view, self.route_results_view))
        hide.grid_remove()
        show.grid()
        self.route_view.set(view)

    @staticmethod
    def _next_monday(today=None):
        today = today or datetime.now().date()
        return today + timedelta(days=(7 - today.weekday()) % 7 or 7)

    def _route_reps_placeholder(self):
        for child in self.route_reps_frame.winfo_children():
            child.destroy()
        ctk.CTkLabel(self.route_reps_frame,
                     text="Connect to list the reps who have visit frequencies.",
                     text_color=TEXT_MUTED).grid(row=0, column=0, padx=10,
                                                 pady=10, sticky="w")

    # -- Route logging / status / plumbing --------------------------------

    def route_log_line(self, text):
        self.route_log.insert("end", text + "\n")
        self.route_log.see("end")

    def route_set_status(self, text):
        self.route_status_label.configure(text=text)

    def _route_start_worker(self, target):
        self.route_cancel_event.clear()
        self._route_set_busy(True)
        self.route_worker = threading.Thread(target=target, daemon=True)
        self.route_worker.start()
        self.after(100, self._route_poll_queue)

    def _route_poll_queue(self):
        try:
            while True:
                kind, payload = self.route_queue.get_nowait()
                if kind == "progress":
                    self._route_on_progress(payload)
                elif kind == "log":
                    self.route_log_line(payload)
                elif kind == "status":
                    self.route_set_status(payload)
                elif kind == "done":
                    payload()
                    self._route_set_busy(False)
                    return
                elif kind == "error":
                    self.route_log.alert(f"ERROR: {payload}")
                    self.route_set_status("Error - see log.")
                    self._route_set_busy(False)
                    return
        except queue.Empty:
            pass
        self.after(100, self._route_poll_queue)

    def _route_on_progress(self, ev):
        if ev.get("total"):
            self.route_progress.set(min(1.0, ev["index"] / ev["total"]))
        if ev.get("message"):
            self.route_set_status(ev["message"])
            if ev.get("status") in ("estimate", "cached") or ev["phase"] == "plan":
                self.route_log_line(ev["message"])
        elif ev.get("total"):
            self.route_set_status(f"{ev['phase'].title()} "
                                  f"{ev['index']}/{ev['total']}")

    def _route_set_busy(self, busy):
        buttons = (self.route_connect_btn, self.route_plan_btn,
                   self.route_map_btn, self.route_csv_btn, self.route_open_btn)
        self.route_cancel_btn.configure(state="normal" if busy else "disabled")
        if busy:
            for btn in buttons:
                btn.configure(state="disabled")
            return
        self.route_connect_btn.configure(state="normal")
        if self.route_data is not None:
            self.route_plan_btn.configure(state="normal")
        if self.route_plan is not None:
            self.route_map_btn.configure(state="normal")
            self.route_csv_btn.configure(state="normal")
        if self.route_map_path:
            self.route_open_btn.configure(state="normal")

    def on_route_cancel(self):
        self.route_cancel_event.set()
        self.route_set_status("Cancelling...")
        self.route_log_line("Cancel requested - stopping after the current step.")

    # -- Reading the form (main thread only) -------------------------------

    def _route_options(self):
        """RouteOptions from the form, or (None, reason)."""
        try:
            start = date.fromisoformat(self.route_start_entry.get().strip())
        except ValueError:
            return None, "Week starting must be a date like 2026-10-12."
        try:
            n_days = int(self.route_days_entry.get())
            max_hours = float(self.route_hours_entry.get())
            max_stops = int(self.route_stops_entry.get())
            service = float(self.route_service_entry.get())
            speed = float(self.route_speed_entry.get())
            road = float(self.route_road_entry.get())
        except ValueError:
            return None, "Days, hours, stops, minutes, speed and road factor " \
                         "must be numbers."
        if not (1 <= n_days <= 31 and 0 < max_hours <= 24 and max_stops >= 1
                and service >= 0 and speed > 0 and road >= 1):
            return None, "One of the limits is out of range."
        weekdays = [i for i, v in enumerate(self.route_weekday_vars) if v.get()]
        if not weekdays:
            return None, "Tick at least one working day."
        holidays, bad = parse_holidays(self.route_holidays_entry.get())
        if bad:
            return None, f"Not a date: {', '.join(bad)}"
        cfg = settings.load_config()
        roles = [(name, (cfg.get("field_roles") or {}).get(name, DEFAULT_ROLE))
                 for name in cfg.get("address_fields") or []]
        return RouteOptions(
            start, n_days=n_days, weekdays=weekdays, holidays=holidays,
            day_start=self.route_daystart_entry.get(), max_hours=max_hours,
            max_stops=max_stops, service_minutes=service, road_factor=road,
            speed_kmh=speed, count_any_rep=self.route_anyrep_var.get(),
            address_roles=roles), ""

    def _route_rep_inputs(self):
        """[(user_id, name, include, address_text)] - snapshot of the form."""
        return [(uid, row["name"], row["var"].get(), row["entry"].get().strip())
                for uid, row in self.route_rep_rows.items()]

    # -- Step 1: connect and load ------------------------------------------

    def on_route_connect(self):
        instance = self.route_instance_entry.get().strip()
        key = self.route_key_entry.get().strip()
        if not (instance and key):
            self.route_set_status("Enter the instance name and API key first.")
            return
        # Named by fingerprint: the instance name is never written to disk.
        instance_key = settings.instance_key(instance)
        try:
            cache = os.path.join(settings.app_data_dir("route_history"),
                                 f"{instance_key}.json")
        except OSError as exc:
            # Only the cache: plan without it rather than refuse to connect.
            cache = None
            self.route_log_line(f"No visit-history cache this session: {exc}")
        self.route_log_line(f"Connecting to '{instance}'...")
        self.route_progress.set(0)

        def work():
            try:
                client = SkynamoClient(instance, key)
                ok, message = client.test_connection()
                if not ok:
                    self.route_queue.put(("error", message))
                    return
                data, err = load_planning_data(
                    client, cache_path=cache,
                    on_progress=lambda ev: self.route_queue.put(("progress", ev)),
                    should_cancel=self.route_cancel_event.is_set)
                if err:
                    self.route_queue.put(("error", err))
                    return

                def finish():
                    self.route_client = client
                    self.route_instance = instance
                    self.route_instance_key = instance_key
                    self.route_data = data
                    self._route_populate_reps(data, instance_key)
                    reps = len(self.route_rep_rows)
                    self.route_log_line(data.history_note)
                    self.route_set_status(
                        f"Loaded {len(data.frequencies)} visit frequencies for "
                        f"{reps} rep(s). Fill in start addresses, then Plan.")
                    self._persist_route_settings()
                self.route_queue.put(("done", finish))
            except Exception as exc:
                self.route_queue.put(("error", str(exc)))

        self._route_start_worker(work)

    def _route_populate_reps(self, data, instance_key):
        for child in self.route_reps_frame.winfo_children():
            child.destroy()
        self.route_rep_rows = {}
        names = {u.get("id"): (u.get("display_name") or u.get("user_name")
                               or f"User {u.get('id')}")
                 for u in data.users}
        counts = {}
        for rec in data.frequencies:
            counts[rec.get("user_id")] = counts.get(rec.get("user_id"), 0) + 1
        saved = ((settings.load_config().get("route_reps") or {})
                 .get(instance_key, {}))
        if not counts:
            ctk.CTkLabel(self.route_reps_frame,
                         text="No visit frequencies on this instance - there "
                              "is nothing due to plan.",
                         text_color=TEXT_MUTED).grid(row=0, column=0, padx=10,
                                                     pady=10, sticky="w")
            return
        ordered = sorted(counts, key=lambda uid: str(names.get(uid, uid)))
        for r, uid in enumerate(ordered):
            remembered = saved.get(str(uid)) or {}
            var = ctk.BooleanVar(value=remembered.get("include", True))
            ctk.CTkCheckBox(self.route_reps_frame, text="", variable=var,
                            width=24, checkbox_width=16, checkbox_height=16,
                            corner_radius=4, border_color=BORDER,
                            fg_color=ACCENT, hover_color=ACCENT_HOVER).grid(
                row=r, column=0, padx=(8, 2), pady=3, sticky="w")
            ctk.CTkLabel(self.route_reps_frame,
                         text=f"{names.get(uid, uid)} ({counts[uid]})",
                         anchor="w", width=170, text_color=TEXT).grid(
                row=r, column=1, padx=(0, 8), pady=3, sticky="w")
            entry = ctk.CTkEntry(self.route_reps_frame, height=28,
                                 corner_radius=8, fg_color=CARD,
                                 border_color=BORDER, border_width=1,
                                 text_color=TEXT,
                                 placeholder_text="start address or lat,lng")
            if remembered.get("address"):
                entry.insert(0, remembered["address"])
            entry.grid(row=r, column=2, padx=(0, 8), pady=3, sticky="ew")
            status = ctk.CTkLabel(self.route_reps_frame, text="", anchor="w",
                                  width=150, text_color=TEXT_MUTED,
                                  font=ctk.CTkFont(size=12))
            status.grid(row=r, column=3, padx=(0, 8), pady=3, sticky="w")
            self.route_rep_rows[uid] = {"name": names.get(uid, str(uid)),
                                        "var": var, "entry": entry,
                                        "status": status}
            if remembered.get("lat") is not None and remembered.get("address"):
                self.route_rep_points[uid] = {
                    "address": remembered["address"],
                    "point": (remembered["lat"], remembered["lng"]),
                    "note": "remembered"}
                status.configure(text="remembered")

    # -- Step 2: plan --------------------------------------------------------

    def on_route_plan(self):
        if self.route_data is None:
            self.route_set_status("Connect and load data first.")
            return
        options, error = self._route_options()
        if options is None:
            self.route_set_status(error)
            return
        inputs = self._route_rep_inputs()          # snapshot, main thread
        known = {uid: dict(v) for uid, v in self.route_rep_points.items()}
        data = self.route_data
        instance = self.route_instance
        zone = "instance time zone" if data.tz else "this PC’s time zone"
        self.route_log_line(
            f"Planning {options.n_days} day(s) from {options.start_date} "
            f"({zone}).")

        def work():
            try:
                geocoder = None
                points, notes, reps = {}, {}, []
                for i, (uid, name, include, text) in enumerate(inputs, 1):
                    if not include:
                        continue
                    have = known.get(uid)
                    if have and have["address"] == text and have.get("point"):
                        point, note, err = have["point"], have["note"], ""
                    else:
                        if text and not resolve_place(text)[0] and geocoder is None:
                            geocoder = NominatimGeocoder()
                        point, note, err = resolve_place(text, geocoder)
                        self.route_queue.put(("progress", {
                            "phase": "geocode", "index": i, "total": len(inputs),
                            "name": name, "status": "", "message": ""}))
                    if self.route_cancel_event.is_set():
                        self.route_queue.put(("error", "Cancelled"))
                        return
                    points[uid] = {"address": text, "point": point,
                                   "note": note or err}
                    notes[uid] = note or err
                    reps.append(RepInput(uid, name, point))
                plan = build_route_plan(
                    data, reps, options, instance=instance,
                    on_progress=lambda ev: self.route_queue.put(("progress", ev)),
                    should_cancel=self.route_cancel_event.is_set)
                if plan.cancelled:
                    # Some reps were never routed: showing it would pass off
                    # half a week as the plan.
                    self.route_queue.put(("error", "Cancelled"))
                    return

                def finish():
                    for uid, info in points.items():
                        self.route_rep_points[uid] = info
                        row = self.route_rep_rows.get(uid)
                        if row:
                            row["status"].configure(
                                text=(notes.get(uid) or "")[:40],
                                text_color=TEXT_MUTED if info["point"] else RED)
                    self.route_plan = plan
                    self.route_map_path = None
                    self._route_populate_tree(plan)
                    self._route_show("Results")
                    self._route_report(plan)
                    self._persist_route_settings()
                self.route_queue.put(("done", finish))
            except GeocodeError as exc:
                self.route_queue.put(("error", f"Address lookup blocked: {exc}"))
            except Exception as exc:
                self.route_queue.put(("error", str(exc)))

        self._route_start_worker(work)

    def _route_populate_tree(self, plan):
        self.route_tree.delete(*self.route_tree.get_children())
        for s in plan.stops:
            if s.status == STATUS_RT_PLANNED:
                tag = ""
            elif s.status in (STATUS_RT_OVER_CAPACITY, STATUS_RT_OUT_OF_RANGE):
                tag = "low"
            else:
                tag = "skip"
            self.route_tree.insert("", "end", tags=(tag,) if tag else (), values=(
                s.rep_name, s.day.strftime("%a %d %b") if s.day else "",
                s.sequence or "", s.name,
                s.arrive.strftime("%H:%M") if s.arrive else "",
                s.depart.strftime("%H:%M") if s.depart else "",
                f"{s.leg_km:.1f}" if s.day else "", s.status, s.notes))

    def _route_report(self, plan):
        """Summarise the plan on the status line; reasons go to the log."""
        planned = plan.planned()
        unplanned = [s for s in plan.stops if s.status != STATUS_RT_PLANNED]
        reps = len({d.user_id for d in plan.days})
        km = sum(d.km for d in plan.days)
        headline = (f"Planned {len(planned)} visit(s) for {reps} rep(s) over "
                    f"{len(plan.days)} rep-day(s), about {km:,.0f} km.")
        if unplanned:
            headline += f" {len(unplanned)} not planned - see the log."
        self.route_set_status(headline)
        self.route_log_line(headline)
        causes = {}
        for s in unplanned:
            causes[s.error or s.status] = causes.get(s.error or s.status, 0) + 1
        for cause, n in sorted(causes.items(), key=lambda kv: -kv[1]):
            self.route_log_line(f"  - {n} x {cause}")
        for warning in plan.warnings:
            self.route_log_line(f"  ! {warning}")
        # Warnings are things to act on (a far-off start, no address), so the
        # log opens for them; an over-full week is an expected outcome.
        if any(not w.startswith("Visits already scheduled") for w in plan.warnings):
            self.route_log.expand()

    # -- Step 3: outputs -------------------------------------------------------

    def on_route_save_map(self):
        if self.route_plan is None:
            return
        start = self.route_plan.dates[0] if self.route_plan.dates else date.today()
        path = filedialog.asksaveasfilename(
            defaultextension=".html",
            initialfile=f"route_plan_{start:%Y%m%d}.html",
            filetypes=[("Web page", "*.html"), ("All files", "*.*")])
        if not path:
            return
        try:
            build_route_html(self.route_plan, path,
                             title=f"Route plan - week of {start:%d %b %Y}")
        except Exception as exc:     # a locked file, a full disk, a bad path
            self._route_save_failed("map", path, exc)
            return
        self.route_map_path = path
        self.route_open_btn.configure(state="normal")
        self.route_log_line(f"Map and itinerary saved to: {path}")
        self.route_set_status(f"Saved {path}")

    def on_route_open_map(self):
        if self.route_map_path:
            webbrowser.open("file:///" + os.path.abspath(self.route_map_path))

    def on_route_save_csv(self):
        if self.route_plan is None:
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            initialfile=f"route_plan_{datetime.now():%Y%m%d_%H%M%S}.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            write_route_report([s.to_report_row() for s in self.route_plan.stops],
                               path)
        except Exception as exc:     # e.g. the CSV is open in Excel
            self._route_save_failed("CSV", path, exc)
            return
        self.route_log_line(f"CSV saved to: {path}")
        self.route_set_status(f"Saved {path}")

    def _route_save_failed(self, what, path, exc):
        """A save that failed must say so - the status line alone scrolls away."""
        self.route_set_status(f"Could not save the {what} - see the log.")
        self.route_log.alert(f"ERROR: could not save the {what} to {path}: {exc}")

    def _persist_route_settings(self):
        """Plan settings and each rep's start point - never the API key.

        A rep's start address is often their home, so it stays here on this PC
        in config.json; it is only ever sent to OpenStreetMap to look it up.
        """
        if not self.remember_var.get():
            return
        cfg = settings.load_config()
        cfg["route_options"] = {
            "n_days": self.route_days_entry.get().strip(),
            "day_start": self.route_daystart_entry.get().strip(),
            "max_hours": self.route_hours_entry.get().strip(),
            "max_stops": self.route_stops_entry.get().strip(),
            "service_minutes": self.route_service_entry.get().strip(),
            "speed_kmh": self.route_speed_entry.get().strip(),
            "road_factor": self.route_road_entry.get().strip(),
            "weekdays": [i for i, v in enumerate(self.route_weekday_vars)
                         if v.get()],
            "holidays": self.route_holidays_entry.get().strip(),
            "count_any_rep": self.route_anyrep_var.get(),
        }
        if self.route_instance_key and self.route_rep_rows:
            per = (cfg.get("route_reps") or {})
            mine = {}
            for uid, row in self.route_rep_rows.items():
                info = self.route_rep_points.get(uid) or {}
                point = info.get("point")
                text = row["entry"].get().strip()
                mine[str(uid)] = {
                    "address": text, "include": row["var"].get(),
                    "lat": point[0] if point and info.get("address") == text else None,
                    "lng": point[1] if point and info.get("address") == text else None,
                }
            # Keyed by fingerprint, never by name - the same key Connect read
            # them under, not one recomputed now (see settings.instance_key).
            per[self.route_instance_key] = mine
            cfg["route_reps"] = per
        settings.save_config(cfg)

    def _load_route_settings(self, cfg):
        saved = cfg.get("route_options") or {}
        for key, entry in (("n_days", self.route_days_entry),
                           ("day_start", self.route_daystart_entry),
                           ("max_hours", self.route_hours_entry),
                           ("max_stops", self.route_stops_entry),
                           ("service_minutes", self.route_service_entry),
                           ("speed_kmh", self.route_speed_entry),
                           ("road_factor", self.route_road_entry),
                           ("holidays", self.route_holidays_entry)):
            if saved.get(key) not in (None, ""):
                entry.delete(0, "end")
                entry.insert(0, str(saved[key]))
        if isinstance(saved.get("weekdays"), list):
            for i, var in enumerate(self.route_weekday_vars):
                var.set(i in saved["weekdays"])
        self.route_anyrep_var.set(bool(saved.get("count_any_rep", False)))

    def _build_image_tab(self, parent):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        # ----- Header -----
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Product Image Import",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="match images to products by code · preview · upload",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))

        # ----- Top: connection + folder side by side -----
        top = ctk.CTkFrame(parent, fg_color="transparent")
        top.grid(row=1, column=0, padx=16, pady=(6, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=1)

        conn = self._card(top)
        conn.grid(row=0, column=0, padx=(0, 8), pady=0, sticky="nsew")
        self._section_title(conn, "Connection").grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")
        self.img_instance_entry = self._labeled_entry(conn, "Instance name", 1)
        self.img_skynamo_entry = self._labeled_entry(
            conn, "Skynamo API key", 2, show="*")
        self.img_connect_btn = self._button(
            conn, "Connect & Load Products", self.on_img_connect)
        self.img_connect_btn.grid(row=3, column=0, columnspan=2,
                                  padx=14, pady=(6, 14), sticky="ew")

        folder = self._card(top)
        folder.grid(row=0, column=1, padx=(8, 0), pady=0, sticky="nsew")
        folder.grid_columnconfigure(0, weight=1)
        self._section_title(folder, "Image folder").grid(
            row=0, column=0, padx=14, pady=(12, 6), sticky="w")
        self.img_folder_label = ctk.CTkLabel(
            folder, text="No folder selected.", anchor="w",
            wraplength=440, justify="left", text_color=TEXT_MUTED)
        self.img_folder_label.grid(row=1, column=0, padx=14, pady=4, sticky="ew")
        self.img_choose_btn = self._button(
            folder, "Choose folder…", self.on_choose_folder,
            fg_color=FIELD, hover_color=BORDER)
        self.img_choose_btn.grid(row=2, column=0, padx=14, pady=6, sticky="ew")
        ctk.CTkLabel(folder,
                     text="Files are named by product code (PNG/JPG). "
                          "Multiple images: CODE_1, CODE 2, CODE_A. A '/' in "
                          "a code becomes '-' in the filename.",
                     anchor="w", wraplength=440, justify="left",
                     text_color=TEXT_MUTED).grid(
            row=3, column=0, padx=14, pady=(0, 6), sticky="ew")

        self.img_replace_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            folder,
            text="Replace existing images (removes anything already on the product)",
            variable=self.img_replace_var, checkbox_width=20, checkbox_height=20,
            corner_radius=5, border_color=BORDER, fg_color=ACCENT,
            hover_color=ACCENT_HOVER, text_color=TEXT).grid(
            row=4, column=0, padx=14, pady=(0, 4), sticky="w")

        self.img_move_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            folder,
            text=f"After uploading, move processed files into "
                 f"'{IMAGE_FOLDER_SUCCESS}' and '{IMAGE_FOLDER_FAILED}' subfolders",
            variable=self.img_move_var, checkbox_width=20, checkbox_height=20,
            corner_radius=5, border_color=BORDER, fg_color=ACCENT,
            hover_color=ACCENT_HOVER, text_color=TEXT).grid(
            row=5, column=0, padx=14, pady=(0, 4), sticky="w")

        # On by default: a phone photo is several MB, and the bytes are most
        # of an upload's time. Only what is sent changes, never the file.
        self.img_shrink_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            folder,
            text=f"Shrink photos over {format_size(IMAGE_SHRINK_OVER_BYTES)} "
                 f"before uploading (faster; your files are not changed)",
            variable=self.img_shrink_var, checkbox_width=20, checkbox_height=20,
            corner_radius=5, border_color=BORDER, fg_color=ACCENT,
            hover_color=ACCENT_HOVER, text_color=TEXT).grid(
            row=6, column=0, padx=14, pady=(0, 14), sticky="w")

        # ----- Action bar -----
        actions = self._card(parent)
        actions.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        self.img_preview_btn = self._button(
            actions, "Preview (match only)", self.on_img_preview,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.img_preview_btn.pack(side="left", padx=(12, 6), pady=10)
        self.img_upload_btn = self._button(
            actions, "Upload Selected to Skynamo", self.on_img_upload,
            state="disabled", fg_color=GREEN, hover_color=GREEN_HOVER)
        self.img_upload_btn.pack(side="left", padx=6, pady=10)
        self.img_cancel_btn = self._button(
            actions, "Cancel", self.on_img_cancel, state="disabled",
            fg_color=RED, width=90)
        self.img_cancel_btn.pack(side="left", padx=6, pady=10)
        self.img_save_btn = self._button(
            actions, "Save Report CSV", self.on_img_save_report,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.img_save_btn.pack(side="left", padx=6, pady=10)
        self.img_select_all_btn = self._button(
            actions, "Select all", lambda: self._img_set_all_includes(True),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.img_select_all_btn.pack(side="right", padx=(6, 12), pady=10)
        self.img_select_none_btn = self._button(
            actions, "Select none", lambda: self._img_set_all_includes(False),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.img_select_none_btn.pack(side="right", padx=6, pady=10)

        # ----- Results table -----
        table_frame = self._card(parent)
        table_frame.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("include", "file", "code", "product", "seq", "existing",
                   "status")
        self.img_tree = ttk.Treeview(table_frame, columns=columns,
                                     show="headings", style="Dark.Treeview",
                                     height=6)
        headings = {
            "include": ("Use", 45), "file": ("File", 200),
            "code": ("Product code", 120), "product": ("Matched product", 180),
            "seq": ("Seq", 50), "existing": ("Existing", 70),
            "status": ("Status", 150),
        }
        for col, (text, width) in headings.items():
            self.img_tree.heading(col, text=text)
            anchor = "center" if col in ("include", "seq", "existing") else "w"
            self.img_tree.column(col, width=width, anchor=anchor)
        self.img_tree.tag_configure("low", background=ROW_WARN_BG,
                                    foreground=ROW_WARN_FG)
        self.img_tree.tag_configure("skip", foreground=ROW_MUTED_FG)
        self.img_tree.tag_configure("fail", background=ROW_FAIL_BG,
                                    foreground=ROW_FAIL_FG)
        self.img_tree.grid(row=0, column=0, padx=(10, 0), pady=10, sticky="nsew")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical",
                                command=self.img_tree.yview,
                                style="Dark.Vertical.TScrollbar")
        self.img_tree.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="ns")
        self.img_tree.bind("<Button-1>", self._img_on_tree_click)

        # ----- Bottom: progress + status + log -----
        bottom = self._card(parent)
        bottom.grid(row=4, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.img_progress = ctk.CTkProgressBar(
            bottom, progress_color=ACCENT, fg_color=FIELD, height=8,
            corner_radius=4)
        self.img_progress.set(0)
        self.img_progress.grid(row=0, column=0, padx=14, pady=(12, 4),
                               sticky="ew")
        self.img_status_label = self._wrap_to_width(ctk.CTkLabel(
            bottom, text="Ready.", anchor="w", wraplength=980,
            justify="left", text_color=TEXT))
        self.img_status_label.grid(row=1, column=0, padx=14, pady=2, sticky="ew")
        self.img_log = LogPanel(bottom)
        self.img_log.grid(row=2, column=0, padx=14, pady=(2, 12), sticky="ew")

    # -- Image logging / status -------------------------------------------

    def img_log_line(self, text):
        self.img_log.insert("end", text + "\n")
        self.img_log.see("end")

    def img_set_status(self, text):
        self.img_status_label.configure(text=text)

    def _persist_image_settings(self):
        if not self.remember_var.get():
            return
        cfg = settings.load_config()
        cfg["image_replace_existing"] = self.img_replace_var.get()
        cfg["image_move_processed"] = self.img_move_var.get()
        cfg["image_shrink_large"] = self.img_shrink_var.get()
        settings.save_config(cfg)  # merge; never the API key or instance name

    # -- Image worker plumbing --------------------------------------------

    def _img_start_worker(self, target):
        self.img_cancel_event.clear()
        self._img_set_busy(True)
        self.img_worker = threading.Thread(target=target, daemon=True)
        self.img_worker.start()
        self.after(100, self._img_poll_queue)

    def _img_poll_queue(self):
        try:
            while True:
                kind, payload = self.img_queue.get_nowait()
                if kind == "progress":
                    self._img_on_progress(payload)
                elif kind == "log":
                    self.img_log_line(payload)
                elif kind == "status":
                    self.img_set_status(payload)
                elif kind == "ask-key":
                    self._img_ask_for_key(*payload)
                elif kind == "key-ok":
                    # what Connect will use next time too (never saved)
                    self.img_skynamo_entry.delete(0, "end")
                    self.img_skynamo_entry.insert(0, payload)
                    self.img_log_line("New API key accepted - carrying on "
                                      "with the upload.")
                    self.img_set_status("New API key accepted - uploading...")
                elif kind == "done":
                    payload()
                    self._img_set_busy(False)
                    return
                elif kind == "error":
                    self.img_log.alert(f"ERROR: {payload}")
                    self.img_set_status("Error - see log.")
                    self._img_set_busy(False)
                    return
        except queue.Empty:
            pass
        self.after(100, self._img_poll_queue)

    def _img_on_progress(self, ev):
        if ev["total"]:
            self.img_progress.set(ev["index"] / ev["total"])
        self.img_set_status(f"{ev['phase'].title()} {ev['index']}/{ev['total']}: "
                            f"{ev['name']}")

    def _img_set_busy(self, busy):
        self.img_cancel_btn.configure(state="normal" if busy else "disabled")
        for btn in (self.img_connect_btn, self.img_choose_btn,
                    self.img_preview_btn, self.img_upload_btn,
                    self.img_save_btn, self.img_select_all_btn,
                    self.img_select_none_btn):
            btn.configure(state="disabled" if busy else btn.cget("state"))
        if not busy:
            self.img_connect_btn.configure(state="normal")
            self.img_choose_btn.configure(state="normal")
            if self.img_client is not None and self.image_folder:
                self.img_preview_btn.configure(state="normal")
            if self.image_plans:
                self.img_upload_btn.configure(state="normal")
                self.img_select_all_btn.configure(state="normal")
                self.img_select_none_btn.configure(state="normal")
            if self.image_report_rows:
                self.img_save_btn.configure(state="normal")

    # -- Step 1: connect & load products ----------------------------------

    def on_img_connect(self):
        instance = self.img_instance_entry.get().strip()
        skynamo_key = self.img_skynamo_entry.get().strip()
        if not (instance and skynamo_key):
            self.img_set_status("Enter instance name and Skynamo key first.")
            return
        self.img_log_line(f"Connecting to '{instance}'...")

        def work():
            try:
                client = SkynamoClient(instance, skynamo_key)
                ok, message = client.test_connection()
                if not ok:
                    self.img_queue.put(("error", message))
                    return
                self.img_queue.put(("log", "Skynamo credentials OK."))
                self.img_queue.put(("status", "Fetching products..."))
                products = client.fetch_all_products(
                    on_page=lambda n, total: self.img_queue.put((
                        "status", f"Fetched {n}"
                        f"{f' of {total}' if total else ''} products...")))

                def finish():
                    self.img_client = client
                    self.products = products
                    self.img_log_line(f"Loaded {len(products)} products.")
                    self.img_set_status(
                        f"Loaded {len(products)} products. "
                        f"Choose a folder, then Preview.")
                    self._persist_image_settings()
                self.img_queue.put(("done", finish))
            except Exception as exc:
                self.img_queue.put(("error", str(exc)))

        self._img_start_worker(work)

    # -- Step 2: choose folder + preview (match only) ---------------------

    def on_choose_folder(self):
        folder = filedialog.askdirectory(title="Select the image folder")
        if not folder:
            return
        self.image_folder = folder
        self.img_folder_label.configure(text=folder, text_color=TEXT)
        self.img_log_line(f"Image folder: {folder}")
        if self.img_client is not None:
            self.img_preview_btn.configure(state="normal")
        self.img_set_status("Folder selected. Preview to match images.")

    def on_img_preview(self):
        if self.img_client is None:
            self.img_set_status("Connect and load products first.")
            return
        if not self.image_folder:
            self.img_set_status("Choose an image folder first.")
            return
        self.image_plans = []
        self.image_report_rows = []
        self.img_save_btn.configure(state="disabled")
        self._img_clear_tree()
        self.img_log_line("Matching images in: " + self.image_folder)

        def work():
            try:
                plans = image_engine.scan_images(
                    self.products, self.image_folder,
                    on_progress=lambda ev: self.img_queue.put(("progress", ev)),
                    should_cancel=self.img_cancel_event.is_set)

                def finish():
                    self.image_plans = plans
                    self._img_populate_tree(plans)
                    counts = image_engine.summarize(plans)
                    self.img_set_status(
                        self._img_summary_text(counts, preview=True))
                    self._img_log_failures("Match problems")
                    self.img_log_line("Preview complete. Review rows, then "
                                      "'Upload Selected to Skynamo'.")
                self.img_queue.put(("done", finish))
            except Exception as exc:
                self.img_queue.put(("error", str(exc)))

        self._img_start_worker(work)

    # -- Step 3: upload to Skynamo ----------------------------------------

    def on_img_upload(self):
        to_upload = [p for p in self.image_plans if p.include and p.writable]
        if not to_upload:
            self.img_set_status("No images selected to upload.")
            return
        replace = self.img_replace_var.get()
        move_processed = self.img_move_var.get()
        shrink_over = IMAGE_SHRINK_OVER_BYTES if self.img_shrink_var.get() else 0
        self._persist_image_settings()
        self.img_log_line(
            f"Uploading {len(to_upload)} images to Skynamo, "
            f"{IMAGE_UPLOAD_WORKERS} products at a time"
            f"{' (replacing existing)' if replace else ''}...")
        if move_processed:
            self.img_log_line(
                f"Processed files will be moved into '{IMAGE_FOLDER_SUCCESS}' "
                f"and '{IMAGE_FOLDER_FAILED}' under the image folder.")

        def work():
            try:
                report_rows = image_engine.upload_images(
                    self.img_client, self.image_plans,
                    replace_existing=replace, move_processed=move_processed,
                    shrink_over=shrink_over,
                    on_progress=lambda ev: self.img_queue.put(("progress", ev)),
                    should_cancel=self.img_cancel_event.is_set,
                    renew_key=self._img_renew_key)

                def finish():
                    self.image_report_rows = report_rows
                    self._img_refresh_tree_statuses()
                    counts = image_engine.summarize(self.image_plans)
                    self.img_set_status(
                        self._img_summary_text(counts, preview=False))
                    shrunk = image_engine.shrink_summary(self.image_plans)
                    if shrunk:
                        self.img_log_line(shrunk)
                    held = image_engine.limit_summary(self.image_plans)
                    if held:
                        self.img_log.alert(held)
                        self.img_set_status(held)
                    self._img_log_failures("Failures")
                    self._img_log_filing(move_processed)
                    self.img_log_line("Upload complete. Save the report if needed.")
                    self.img_save_btn.configure(state="normal")
                self.img_queue.put(("done", finish))
            except Exception as exc:
                self.img_queue.put(("error", str(exc)))

        self._img_start_worker(work)

    def _img_renew_key(self):
        """upload_images' renew_key - runs on the upload worker thread.

        The uploads are paused while this runs. Asks the main thread for
        another key, tries it (client.try_api_key puts the old one back if it
        is refused), and asks again until one works, the user stops, or the
        run is cancelled. The key lives only in memory, like the first one.
        """
        message = ("The API key has reached its daily call limit, so the "
                   "upload is paused. Enter another API key for this "
                   "instance to carry on - images already sent are attached "
                   "as soon as it is in. Or stop: the images not yet "
                   "uploaded stay in the folder for the next run.")
        while not self.img_cancel_event.is_set():
            reply = queue.Queue()
            self.img_queue.put(("ask-key", (message, reply)))
            key = None
            while key is None:
                if self.img_cancel_event.is_set():
                    return False
                try:
                    key = reply.get(timeout=0.2)
                except queue.Empty:
                    pass
            if not key:
                return False                    # the user chose to stop
            ok, result = self.img_client.try_api_key(key)
            if ok:
                self.img_queue.put(("key-ok", key))
                return True
            message = (f"That key did not work: {result} Try another "
                       f"key, or stop.")
        return False

    def _img_ask_for_key(self, message, reply):
        """Main thread: a small dialog for another API key. Answers `reply`
        exactly once - the key, or "" to stop."""
        self.img_log.alert("The API key has reached its daily call limit - "
                           "upload paused, waiting for another key.")
        self.img_set_status("Paused: the API key has reached its daily call "
                            "limit.")
        dialog = ctk.CTkToplevel(self, fg_color=CARD)
        dialog.title("API call limit reached")
        dialog.resizable(False, False)
        dialog.transient(self)
        answered = []

        def answer(value):
            if answered:
                return
            answered.append(value)
            reply.put(value)
            self._img_key_dialog = None
            try:
                dialog.grab_release()
                dialog.destroy()
            except Exception:
                pass

        def go():
            key = entry.get().strip()
            if key:                 # an empty box is not an answer
                answer(key)
            else:
                entry.focus_set()

        ctk.CTkLabel(dialog, text=message, text_color=TEXT, justify="left",
                     anchor="w", wraplength=420).grid(
            row=0, column=0, columnspan=2, padx=18, pady=(16, 10), sticky="w")
        entry = self._entry(dialog, show="*")
        entry.grid(row=1, column=0, columnspan=2, padx=18, pady=(0, 12),
                   sticky="ew")
        stop_btn = self._button(dialog, "Stop uploading",
                                lambda: answer(""), fg_color=FIELD)
        stop_btn.grid(row=2, column=0, padx=(18, 6), pady=(0, 16),
                      sticky="ew")
        go_btn = self._button(dialog, "Continue with this key", go)
        go_btn.grid(row=2, column=1, padx=(6, 18), pady=(0, 16), sticky="ew")
        dialog.grid_columnconfigure((0, 1), weight=1)
        entry.bind("<Return>", lambda _e: go())
        dialog.protocol("WM_DELETE_WINDOW", lambda: answer(""))
        dialog.answer, dialog.go, dialog.entry = answer, go, entry
        self._img_key_dialog = dialog
        dialog.after(50, lambda: (dialog.winfo_exists() and
                                  (dialog.grab_set(), entry.focus_set())))

    def on_img_cancel(self):
        self.img_cancel_event.set()
        if self._img_key_dialog is not None:
            self._img_key_dialog.answer("")
        self.img_set_status("Cancelling...")
        self.img_log_line("Cancel requested - finishing the images already on "
                          "their way, then stopping.")

    # -- Step 4: save report ----------------------------------------------

    def on_img_save_report(self):
        rows = (self.image_report_rows
                or [p.to_report_row() for p in self.image_plans])
        if not rows:
            self.img_set_status("Nothing to save yet.")
            return
        default = (f"product_images_report_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=default,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        image_engine.write_report(rows, path)
        self.img_log_line(f"Report saved to: {path}")
        self.img_set_status(f"Report saved to {path}")

    def _img_log_failures(self, header):
        """Log why images failed, grouped by reason (commonest first).

        The status label is overwritten by the next progress event and the
        table has no notes column, so without this the reason only ever
        reaches the saved CSV.
        """
        groups = image_engine.failure_reasons(self.image_plans)
        if not groups:
            return
        total = sum(count for _reason, count, _eg in groups)
        self.img_log.expand()        # the reasons are the point of this panel
        self.img_log_line(f"{header}: {total} image(s) did not make it in.")
        for reason, count, example in groups:
            if count == 1:
                self.img_log_line(f"  - {example}: {reason}")
            else:
                self.img_log_line(f"  - {count} image(s): {reason}")
                self.img_log_line(f"      e.g. {example}")
        self.img_log_line("  Save Report CSV for the full per-image list.")
        # The log shows a few lines and scrolls to the bottom, so on a large
        # run the reason everything failed would scroll straight out of view.
        # The status line does not scroll.
        top_reason, top_count, _eg = groups[0]
        headline = (f"{total} image(s) failed. "
                    + (f"Commonest ({top_count}): {top_reason}"
                       if len(groups) > 1 else top_reason))
        self.img_set_status(headline)

    def _img_log_filing(self, requested):
        """Log where the processed files went (and any that could not move)."""
        if not requested:
            return
        filed = image_engine.filing_summary(self.image_plans)
        if filed:
            self.img_log_line("Filed: " + ", ".join(
                f"{n} into '{name}'" for name, n in sorted(filed.items())))
        stuck = image_engine.filing_failures(self.image_plans)
        for plan in stuck:
            self.img_log_line(f"  NOT moved - {plan.filename}: {plan.notes}")
        if not filed and not stuck:
            self.img_log_line(
                "Nothing to file - the run was cancelled, or no image "
                "reached an outcome.")

    # -- Image tree helpers -----------------------------------------------

    def _img_clear_tree(self):
        self.img_tree.delete(*self.img_tree.get_children())
        self.img_tree_item_to_plan = {}

    def _img_row_tag(self, plan):
        if plan.status in (STATUS_IMG_NO_MATCH, STATUS_IMG_BAD_FORMAT):
            return "skip"
        if plan.status == STATUS_IMG_UPLOAD_FAILED:
            return "fail"
        if plan.status == STATUS_IMG_AMBIGUOUS:
            return "low"
        return ""

    def _img_plan_values(self, plan):
        check = CHECK_ON if (plan.include and plan.writable) else CHECK_OFF
        if not plan.writable:
            check = ""
        existing = (len(plan.product.get("files") or [])
                    if plan.product else "")
        return (check, plan.filename, plan.product_code, plan.product_name,
                plan.sequence or "", existing, plan.status)

    def _img_populate_tree(self, plans):
        self._img_clear_tree()
        for plan in plans:
            tag = self._img_row_tag(plan)
            iid = self.img_tree.insert("", "end",
                                       values=self._img_plan_values(plan),
                                       tags=(tag,) if tag else ())
            self.img_tree_item_to_plan[iid] = plan

    def _img_refresh_tree_statuses(self):
        for iid, plan in self.img_tree_item_to_plan.items():
            tag = self._img_row_tag(plan)
            self.img_tree.item(iid, values=self._img_plan_values(plan),
                               tags=(tag,) if tag else ())

    def _img_on_tree_click(self, event):
        if self.img_tree.identify("region", event.x, event.y) != "cell":
            return
        if self.img_tree.identify_column(event.x) != "#1":  # only the Use column
            return
        iid = self.img_tree.identify_row(event.y)
        plan = self.img_tree_item_to_plan.get(iid)
        if not plan or not plan.writable:
            return
        plan.include = not plan.include
        self.img_tree.set(iid, "include",
                          CHECK_ON if plan.include else CHECK_OFF)

    def _img_set_all_includes(self, value):
        for iid, plan in self.img_tree_item_to_plan.items():
            if plan.writable:
                plan.include = value
                self.img_tree.set(iid, "include",
                                  CHECK_ON if value else CHECK_OFF)

    def _img_summary_text(self, counts, preview):
        matched = counts.get(STATUS_IMG_PENDING, 0)
        if not preview:
            matched += counts.get(STATUS_IMG_UPLOADED, 0)
        parts = [
            f"matched={matched}",
            f"uploaded={counts.get(STATUS_IMG_UPLOADED, 0)}",
            f"no-match={counts.get(STATUS_IMG_NO_MATCH, 0)}",
            f"ambiguous={counts.get(STATUS_IMG_AMBIGUOUS, 0)}",
            f"bad-format={counts.get(STATUS_IMG_BAD_FORMAT, 0)}",
        ]
        if not preview:
            parts.append(f"upload-fail={counts.get(STATUS_IMG_UPLOAD_FAILED, 0)}")
        label = "Preview" if preview else "Done"
        return f"{label}:  " + "   ".join(parts)

    # ====================================================================
    # Manage Images tab (view / remove images already on a product)
    # ====================================================================

    def _build_manage_tab(self, parent):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(2, weight=1)

        # ----- Header -----
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Manage Product Images",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="view a product's images · remove (detach) them",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))

        # ----- Lookup + actions -----
        top = self._card(parent)
        top.grid(row=1, column=0, padx=16, pady=(6, 6), sticky="ew")
        top.grid_columnconfigure(1, weight=1)
        self._section_title(top, "Find product").grid(
            row=0, column=0, columnspan=3, padx=14, pady=(12, 6), sticky="w")
        ctk.CTkLabel(top, text="Product code", anchor="w",
                     text_color=TEXT).grid(row=1, column=0, padx=(14, 6),
                                           pady=4, sticky="w")
        self.mgmt_code_entry = self._entry(top)
        self.mgmt_code_entry.grid(row=1, column=1, padx=(0, 6), pady=4,
                                  sticky="ew")
        self.mgmt_load_btn = self._button(top, "Load Images",
                                          self.on_mgmt_load, width=140)
        self.mgmt_load_btn.grid(row=1, column=2, padx=(0, 14), pady=4)
        self._wrap_to_width(ctk.CTkLabel(
            top,
            text="Connect & load products in Product Images first. "
                 "Removing an image detaches it from this product (Skynamo has "
                 "no delete); the file itself may remain on the server.",
            anchor="w", wraplength=900, justify="left",
            text_color=TEXT_MUTED)).grid(row=2, column=0, columnspan=3,
                                         padx=14, pady=(2, 6), sticky="ew")

        actions = ctk.CTkFrame(top, fg_color="transparent")
        actions.grid(row=3, column=0, columnspan=3, padx=10, pady=(0, 10),
                     sticky="ew")
        self.mgmt_delete_btn = self._button(
            actions, "Remove Selected from Product", self.on_mgmt_delete,
            state="disabled", kind="danger")
        self.mgmt_delete_btn.pack(side="left", padx=(4, 6), pady=4)
        self.mgmt_cancel_btn = self._button(
            actions, "Cancel", self.on_mgmt_cancel, state="disabled",
            fg_color=FIELD, hover_color=BORDER, width=90)
        self.mgmt_cancel_btn.pack(side="left", padx=6, pady=4)
        self.mgmt_save_btn = self._button(
            actions, "Save Report CSV", self.on_mgmt_save_report,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.mgmt_save_btn.pack(side="left", padx=6, pady=4)
        self.mgmt_select_all_btn = self._button(
            actions, "Select all", lambda: self._mgmt_set_all_deletes(True),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.mgmt_select_all_btn.pack(side="right", padx=(6, 4), pady=4)
        self.mgmt_select_none_btn = self._button(
            actions, "Select none", lambda: self._mgmt_set_all_deletes(False),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.mgmt_select_none_btn.pack(side="right", padx=6, pady=4)

        # ----- Results table -----
        table_frame = self._card(parent)
        table_frame.grid(row=2, column=0, padx=16, pady=6, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("remove", "filename", "guid", "status")
        self.mgmt_tree = ttk.Treeview(table_frame, columns=columns,
                                      show="headings", style="Dark.Treeview",
                                      height=6)
        headings = {
            "remove": ("Remove", 70), "filename": ("Filename", 280),
            "guid": ("File GUID", 320), "status": ("Status", 140),
        }
        for col, (text, width) in headings.items():
            self.mgmt_tree.heading(col, text=text)
            anchor = "center" if col == "remove" else "w"
            self.mgmt_tree.column(col, width=width, anchor=anchor)
        self.mgmt_tree.tag_configure("skip", foreground=ROW_MUTED_FG)
        self.mgmt_tree.tag_configure("fail", background=ROW_FAIL_BG,
                                     foreground=ROW_FAIL_FG)
        self.mgmt_tree.tag_configure("gone", foreground=ROW_OK_FG)
        self.mgmt_tree.grid(row=0, column=0, padx=(10, 0), pady=10,
                            sticky="nsew")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical",
                                command=self.mgmt_tree.yview,
                                style="Dark.Vertical.TScrollbar")
        self.mgmt_tree.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="ns")
        self.mgmt_tree.bind("<Button-1>", self._mgmt_on_tree_click)

        # ----- Bottom: progress + status + log -----
        bottom = self._card(parent)
        bottom.grid(row=3, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.mgmt_progress = ctk.CTkProgressBar(
            bottom, progress_color=ACCENT, fg_color=FIELD, height=8,
            corner_radius=4)
        self.mgmt_progress.set(0)
        self.mgmt_progress.grid(row=0, column=0, padx=14, pady=(12, 4),
                                sticky="ew")
        self.mgmt_status_label = ctk.CTkLabel(bottom, text="Ready.", anchor="w",
                                              text_color=TEXT)
        self.mgmt_status_label.grid(row=1, column=0, padx=14, pady=2,
                                    sticky="ew")
        self.mgmt_log = LogPanel(bottom)
        self.mgmt_log.grid(row=2, column=0, padx=14, pady=(2, 12), sticky="ew")

    # -- Manage logging / status ------------------------------------------

    def mgmt_log_line(self, text):
        self.mgmt_log.insert("end", text + "\n")
        self.mgmt_log.see("end")

    def mgmt_set_status(self, text):
        self.mgmt_status_label.configure(text=text)

    # -- Manage worker plumbing -------------------------------------------

    def _mgmt_start_worker(self, target):
        self.mgmt_cancel_event.clear()
        self._mgmt_set_busy(True)
        self.mgmt_worker = threading.Thread(target=target, daemon=True)
        self.mgmt_worker.start()
        self.after(100, self._mgmt_poll_queue)

    def _mgmt_poll_queue(self):
        try:
            while True:
                kind, payload = self.mgmt_queue.get_nowait()
                if kind == "progress":
                    self._mgmt_on_progress(payload)
                elif kind == "log":
                    self.mgmt_log_line(payload)
                elif kind == "status":
                    self.mgmt_set_status(payload)
                elif kind == "done":
                    payload()
                    self._mgmt_set_busy(False)
                    return
                elif kind == "error":
                    self.mgmt_log.alert(f"ERROR: {payload}")
                    self.mgmt_set_status("Error - see log.")
                    self._mgmt_set_busy(False)
                    return
        except queue.Empty:
            pass
        self.after(100, self._mgmt_poll_queue)

    def _mgmt_on_progress(self, ev):
        if ev["total"]:
            self.mgmt_progress.set(ev["index"] / ev["total"])
        self.mgmt_set_status(f"{ev['phase'].title()} {ev['index']}/{ev['total']}:"
                             f" {ev['name']}")

    def _mgmt_set_busy(self, busy):
        self.mgmt_cancel_btn.configure(state="normal" if busy else "disabled")
        for btn in (self.mgmt_load_btn, self.mgmt_delete_btn,
                    self.mgmt_save_btn, self.mgmt_select_all_btn,
                    self.mgmt_select_none_btn):
            btn.configure(state="disabled" if busy else btn.cget("state"))
        if not busy:
            self.mgmt_load_btn.configure(state="normal")
            if any(img.status == STATUS_ATT_LOADED
                   for img in self.attached_images):
                self.mgmt_delete_btn.configure(state="normal")
                self.mgmt_select_all_btn.configure(state="normal")
                self.mgmt_select_none_btn.configure(state="normal")
            if self.mgmt_report_rows:
                self.mgmt_save_btn.configure(state="normal")

    # -- Step 1: load a product's attached images -------------------------

    def on_mgmt_load(self):
        if self.img_client is None or not self.products:
            self.mgmt_set_status(
                "Connect & load products in Product Images first.")
            return
        code = self.mgmt_code_entry.get().strip()
        if not code:
            self.mgmt_set_status("Enter a product code.")
            return
        product = next((p for p in self.products
                        if product_code_of(p).casefold() == code.casefold()),
                       None)
        if product is None:
            self.mgmt_set_status(f"No product with code '{code}'.")
            return
        self.mgmt_product = product
        self.attached_images = []
        self.mgmt_report_rows = []
        self.mgmt_save_btn.configure(state="disabled")
        self._mgmt_clear_tree()
        files = product.get("files") or []
        self.mgmt_log_line(
            f"Loading {len(files)} image(s) for product "
            f"'{product_code_of(product)}'...")
        if not files:
            self.mgmt_set_status("This product has no attached images.")
            return

        def work():
            try:
                images = image_engine.list_attached_images(
                    self.img_client, product,
                    on_progress=lambda ev: self.mgmt_queue.put(("progress", ev)),
                    should_cancel=self.mgmt_cancel_event.is_set)

                def finish():
                    self.attached_images = images
                    self._mgmt_populate_tree(images)
                    loaded = sum(1 for i in images
                                 if i.status == STATUS_ATT_LOADED)
                    failed = sum(1 for i in images
                                 if i.status == STATUS_ATT_FETCH_FAILED)
                    self.mgmt_set_status(
                        f"Loaded {loaded} image(s)"
                        f"{f', {failed} name(s) unresolved' if failed else ''}. "
                        f"Tick images to remove, then 'Remove Selected'.")
                self.mgmt_queue.put(("done", finish))
            except Exception as exc:
                self.mgmt_queue.put(("error", str(exc)))

        self._mgmt_start_worker(work)

    # -- Step 2: remove selected images -----------------------------------

    def on_mgmt_delete(self):
        to_delete = [i for i in self.attached_images if i.delete]
        if not to_delete:
            self.mgmt_set_status("No images ticked for removal.")
            return
        product = self.mgmt_product
        self.mgmt_log_line(
            f"Removing {len(to_delete)} image(s) from "
            f"'{product_code_of(product)}'...")

        def work():
            try:
                report_rows = image_engine.delete_selected_images(
                    self.img_client, product, self.attached_images,
                    on_progress=lambda ev: self.mgmt_queue.put(("progress", ev)),
                    should_cancel=self.mgmt_cancel_event.is_set)
                # Keep the in-memory product's files in sync with what remains,
                # so the Product Images tab's "Existing" count stays accurate.
                remaining = [i.guid for i in self.attached_images
                             if i.status != STATUS_ATT_DELETED]
                product["files"] = remaining

                def finish():
                    self.mgmt_report_rows = report_rows
                    self._mgmt_refresh_tree_statuses()
                    removed = sum(1 for i in self.attached_images
                                  if i.status == STATUS_ATT_DELETED)
                    self.mgmt_set_status(
                        f"Removed {removed} image(s). Save the report if needed.")
                    self.mgmt_log_line("Done.")
                    self.mgmt_save_btn.configure(state="normal")
                self.mgmt_queue.put(("done", finish))
            except Exception as exc:
                self.mgmt_queue.put(("error", str(exc)))

        self._mgmt_start_worker(work)

    def on_mgmt_cancel(self):
        self.mgmt_cancel_event.set()
        self.mgmt_set_status("Cancelling...")
        self.mgmt_log_line("Cancel requested - stopping after current item.")

    def on_mgmt_save_report(self):
        rows = (self.mgmt_report_rows
                or [i.to_report_row() for i in self.attached_images])
        if not rows:
            self.mgmt_set_status("Nothing to save yet.")
            return
        default = (f"product_images_removed_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=default,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        image_engine.write_report(
            rows, path, fieldnames=ATTACHED_IMAGE_REPORT_FIELDNAMES)
        self.mgmt_log_line(f"Report saved to: {path}")
        self.mgmt_set_status(f"Report saved to {path}")

    # -- Manage tree helpers ----------------------------------------------

    def _mgmt_clear_tree(self):
        self.mgmt_tree.delete(*self.mgmt_tree.get_children())
        self.mgmt_tree_item_to_img = {}

    def _mgmt_row_tag(self, img):
        if img.status == STATUS_ATT_FETCH_FAILED:
            return "skip"
        if img.status == STATUS_ATT_DELETE_FAILED:
            return "fail"
        if img.status == STATUS_ATT_DELETED:
            return "gone"
        return ""

    def _mgmt_deletable(self, img):
        return img.status in (STATUS_ATT_LOADED, STATUS_ATT_DELETE_FAILED)

    def _mgmt_img_values(self, img):
        check = CHECK_ON if img.delete else CHECK_OFF
        if not self._mgmt_deletable(img):
            check = ""
        return (check, img.filename, img.guid, img.status)

    def _mgmt_populate_tree(self, images):
        self._mgmt_clear_tree()
        for img in images:
            tag = self._mgmt_row_tag(img)
            iid = self.mgmt_tree.insert("", "end",
                                        values=self._mgmt_img_values(img),
                                        tags=(tag,) if tag else ())
            self.mgmt_tree_item_to_img[iid] = img

    def _mgmt_refresh_tree_statuses(self):
        for iid, img in self.mgmt_tree_item_to_img.items():
            tag = self._mgmt_row_tag(img)
            self.mgmt_tree.item(iid, values=self._mgmt_img_values(img),
                                tags=(tag,) if tag else ())

    def _mgmt_on_tree_click(self, event):
        if self.mgmt_tree.identify("region", event.x, event.y) != "cell":
            return
        if self.mgmt_tree.identify_column(event.x) != "#1":  # Remove column
            return
        iid = self.mgmt_tree.identify_row(event.y)
        img = self.mgmt_tree_item_to_img.get(iid)
        if not img or not self._mgmt_deletable(img):
            return
        img.delete = not img.delete
        self.mgmt_tree.set(iid, "remove",
                           CHECK_ON if img.delete else CHECK_OFF)

    def _mgmt_set_all_deletes(self, value):
        for iid, img in self.mgmt_tree_item_to_img.items():
            if self._mgmt_deletable(img):
                img.delete = value
                self.mgmt_tree.set(iid, "remove",
                                   CHECK_ON if value else CHECK_OFF)

    # ====================================================================
    # Reporting tab
    # ====================================================================

    def _build_reporting_tab(self, parent):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        # ----- Header -----
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Reporting Extract",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="Reporting API · plan · extract to local store",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))

        # ----- Top: connection + extract options -----
        top = ctk.CTkFrame(parent, fg_color="transparent")
        top.grid(row=1, column=0, padx=16, pady=(6, 6), sticky="ew")
        top.grid_columnconfigure(0, weight=1)
        top.grid_columnconfigure(1, weight=1)

        conn = self._card(top)
        conn.grid(row=0, column=0, padx=(0, 8), pady=0, sticky="nsew")
        self._section_title(conn, "Reporting API credentials").grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")
        self.rpt_id_entry = self._labeled_entry(conn, "Client ID", 1, show="*")
        self.rpt_secret_entry = self._labeled_entry(
            conn, "Client Secret", 2, show="*")
        ctk.CTkLabel(conn,
                     text="Skynamo insights → Settings → Integration Tokens →\n"
                          "\"Add client credential\"  (not \"Add access token\").\n"
                          "This is a separate paid add-on from the API key.",
                     anchor="w", justify="left", wraplength=420,
                     text_color=TEXT_MUTED).grid(
            row=3, column=0, columnspan=2, padx=14, pady=(2, 4), sticky="ew")
        self.rpt_connect_btn = self._button(
            conn, "Connect to Reporting API", self.on_rpt_connect)
        self.rpt_connect_btn.grid(row=4, column=0, columnspan=2,
                                  padx=14, pady=(6, 14), sticky="ew")

        opts = self._card(top)
        opts.grid(row=0, column=1, padx=(8, 0), pady=0, sticky="nsew")
        opts.grid_columnconfigure(0, weight=1)
        self._section_title(opts, "What to extract").grid(
            row=0, column=0, padx=14, pady=(12, 6), sticky="w")

        period_row = ctk.CTkFrame(opts, fg_color="transparent")
        period_row.grid(row=1, column=0, padx=14, pady=4, sticky="ew")
        ctk.CTkLabel(period_row, text="Reporting period", anchor="w",
                     text_color=TEXT).pack(side="left")
        self.rpt_period_var = ctk.StringVar(
            value=PERIOD_LABEL_BY_KEY[DEFAULT_REPORTING_PERIOD])
        self.rpt_period_var.trace_add("write",
                                      lambda *_: self._rpt_update_hint())
        ctk.CTkOptionMenu(
            period_row, values=PERIOD_LABELS, variable=self.rpt_period_var,
            width=210, height=28, corner_radius=8, fg_color=FIELD,
            button_color=BORDER, button_hover_color=ACCENT, text_color=TEXT,
            dropdown_fg_color=CARD, dropdown_text_color=TEXT,
            dropdown_hover_color=BORDER).pack(side="right")

        entities_row = ctk.CTkFrame(opts, fg_color="transparent")
        entities_row.grid(row=2, column=0, padx=14, pady=4, sticky="ew")
        # Wrapped, not packed in one line: five entities already overflowed the
        # card and clipped the last one, and the registry can declare more.
        columns = 3
        for col in range(columns):
            entities_row.grid_columnconfigure(col, weight=1, uniform="ent")
        for i, entity in enumerate(REPORTING_ENTITIES):
            var = ctk.BooleanVar(value=True)
            var.trace_add("write", lambda *_: self._rpt_update_hint())
            ctk.CTkCheckBox(entities_row, text=entity, variable=var,
                            checkbox_width=18, checkbox_height=18,
                            corner_radius=4, border_color=BORDER,
                            fg_color=ACCENT, hover_color=ACCENT_HOVER,
                            text_color=TEXT).grid(
                row=i // columns, column=i % columns, sticky="w",
                padx=(0, 10), pady=3)
            self.rpt_entity_vars[entity] = var

        self.rpt_hint_label = ctk.CTkLabel(
            opts, text="", anchor="w", justify="left", wraplength=430,
            text_color=TEXT_MUTED)
        self.rpt_hint_label.grid(row=3, column=0, padx=14, pady=(4, 4),
                                 sticky="ew")
        self.rpt_store_label = ctk.CTkLabel(
            opts, text="", anchor="w", justify="left", wraplength=430,
            text_color=TEXT_MUTED)
        self.rpt_store_label.grid(row=4, column=0, padx=14, pady=(0, 14),
                                  sticky="ew")

        # ----- Action bar -----
        actions = self._card(parent)
        actions.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        self.rpt_plan_btn = self._button(
            actions, "Plan Extract (no calls)", self.on_rpt_plan,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.rpt_plan_btn.pack(side="left", padx=(12, 6), pady=10)
        self.rpt_run_btn = self._button(
            actions, "Run Extract", self.on_rpt_run, state="disabled",
            fg_color=GREEN, hover_color=GREEN_HOVER)
        self.rpt_run_btn.pack(side="left", padx=6, pady=10)
        self.rpt_cancel_btn = self._button(
            actions, "Cancel", self.on_rpt_cancel, state="disabled",
            fg_color=RED, width=90)
        self.rpt_cancel_btn.pack(side="left", padx=6, pady=10)
        self.rpt_save_btn = self._button(
            actions, "Save Report CSV", self.on_rpt_save_report,
            state="disabled", fg_color=FIELD, hover_color=BORDER)
        self.rpt_save_btn.pack(side="left", padx=6, pady=10)
        self.rpt_select_all_btn = self._button(
            actions, "Select all", lambda: self._rpt_set_all_includes(True),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.rpt_select_all_btn.pack(side="right", padx=(6, 12), pady=10)
        self.rpt_select_none_btn = self._button(
            actions, "Select none", lambda: self._rpt_set_all_includes(False),
            state="disabled", width=96, fg_color=FIELD, hover_color=BORDER)
        self.rpt_select_none_btn.pack(side="right", padx=6, pady=10)

        # ----- Results table -----
        table_frame = self._card(parent)
        table_frame.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("include", "entity", "mode", "period", "rows", "status")
        self.rpt_tree = ttk.Treeview(table_frame, columns=columns,
                                     show="headings", style="Dark.Treeview",
                                     height=6)
        headings = {
            "include": ("Use", 45), "entity": ("Entity", 150),
            "mode": ("Mode", 90), "period": ("Period", 130),
            "rows": ("Rows", 70), "status": ("Status", 160),
        }
        for col, (text, width) in headings.items():
            self.rpt_tree.heading(col, text=text)
            anchor = "center" if col in ("include", "rows") else "w"
            self.rpt_tree.column(col, width=width, anchor=anchor)
        self.rpt_tree.tag_configure("low", background=ROW_WARN_BG,
                                    foreground=ROW_WARN_FG)
        self.rpt_tree.tag_configure("skip", foreground=ROW_MUTED_FG)
        self.rpt_tree.tag_configure("fail", background=ROW_FAIL_BG,
                                    foreground=ROW_FAIL_FG)
        self.rpt_tree.grid(row=0, column=0, padx=(10, 0), pady=10,
                           sticky="nsew")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical",
                                command=self.rpt_tree.yview,
                                style="Dark.Vertical.TScrollbar")
        self.rpt_tree.configure(yscrollcommand=yscroll.set)
        yscroll.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="ns")
        self.rpt_tree.bind("<Button-1>", self._rpt_on_tree_click)

        # ----- Bottom: progress + status + log -----
        bottom = self._card(parent)
        bottom.grid(row=4, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.rpt_progress = ctk.CTkProgressBar(
            bottom, progress_color=ACCENT, fg_color=FIELD, height=8,
            corner_radius=4)
        self.rpt_progress.set(0)
        self.rpt_progress.grid(row=0, column=0, padx=14, pady=(12, 4),
                               sticky="ew")
        self.rpt_status_label = ctk.CTkLabel(bottom, text="Ready.", anchor="w",
                                             text_color=TEXT)
        self.rpt_status_label.grid(row=1, column=0, padx=14, pady=2,
                                   sticky="ew")
        self.rpt_log = LogPanel(bottom)
        self.rpt_log.grid(row=2, column=0, padx=14, pady=(2, 12), sticky="ew")

        self._rpt_update_hint()
        self._rpt_refresh_store_label()

    # -- Reporting logging / status ---------------------------------------

    def rpt_log_line(self, text):
        self.rpt_log.insert("end", text + "\n")
        self.rpt_log.see("end")

    def rpt_set_status(self, text):
        self.rpt_status_label.configure(text=text)

    def _rpt_period(self):
        return PERIOD_BY_LABEL.get(self.rpt_period_var.get(),
                                   DEFAULT_REPORTING_PERIOD)

    def _rpt_selected_entities(self):
        return [name for name, var in self.rpt_entity_vars.items() if var.get()]

    def _rpt_update_hint(self):
        """Show the period's published query allowance vs what's selected."""
        period = self._rpt_period()
        selected = self._rpt_selected_entities()
        max_calls, window = report_engine.rate_limit_for(period)
        billed = [e for e in selected
                  if REPORTING_ENTITIES[e].get("has_period")]
        text = (f"'{period}' allows {max_calls} queries per {window}s. "
                f"{len(billed)} of {len(selected)} selected entities count "
                f"against it.")
        if len(billed) > max_calls:
            text += "  This selection will be throttled - it will still finish, just slower."
        self.rpt_hint_label.configure(text=text)

    def _rpt_refresh_store_label(self):
        """Show where the store is and what's in it.

        Deliberately does not create the database just to render a label - if
        no extract has run yet there is nothing to open.
        """
        path = default_store_path()
        if self.rpt_store is None and not os.path.exists(path):
            self.rpt_store_label.configure(
                text=f"Store: {path}\n(created on the first extract)")
            return
        try:
            store = self.rpt_store or ReportStore(path)
            counts = store.counts()
            runs = store.last_runs()
            if self.rpt_store is None:
                store.close()
        except Exception as exc:
            self.rpt_store_label.configure(text=f"Store unavailable: {exc}")
            return
        live = {t: n for t, n in counts.items() if n}
        summary = ", ".join(f"{t}={n}" for t, n in sorted(live.items())) or "empty"
        last = ""
        if runs:
            newest = max(runs.values(), key=lambda r: r["run_id"])
            if newest["started_at"]:
                last = f"  Last extract: {newest['started_at']}."
        self.rpt_store_label.configure(
            text=f"Store: {default_store_path()}\nRows: {summary}.{last}")

    def _persist_reporting_settings(self):
        if not self.remember_var.get():
            return
        cfg = settings.load_config()
        cfg["reporting_period"] = self._rpt_period()
        cfg["reporting_entities"] = self._rpt_selected_entities()
        settings.save_config(cfg)  # merge; credentials are never persisted

    # -- Reporting worker plumbing ----------------------------------------

    def _rpt_start_worker(self, target):
        self.rpt_cancel_event.clear()
        self._rpt_set_busy(True)
        self.rpt_worker = threading.Thread(target=target, daemon=True)
        self.rpt_worker.start()
        self.after(100, self._rpt_poll_queue)

    def _rpt_poll_queue(self):
        try:
            while True:
                kind, payload = self.rpt_queue.get_nowait()
                if kind == "progress":
                    self._rpt_on_progress(payload)
                elif kind == "log":
                    self.rpt_log_line(payload)
                elif kind == "status":
                    self.rpt_set_status(payload)
                elif kind == "done":
                    payload()
                    self._rpt_set_busy(False)
                    return
                elif kind == "error":
                    self.rpt_log.alert(f"ERROR: {payload}")
                    self.rpt_set_status("Error - see log.")
                    self._rpt_set_busy(False)
                    return
        except queue.Empty:
            pass
        self.after(100, self._rpt_poll_queue)

    def _rpt_on_progress(self, ev):
        if ev["total"]:
            self.rpt_progress.set(ev["index"] / ev["total"])
        self.rpt_set_status(f"{ev['phase'].title()} {ev['index']}/{ev['total']}: "
                            f"{ev['name']}")

    def _rpt_set_busy(self, busy):
        self.rpt_cancel_btn.configure(state="normal" if busy else "disabled")
        for btn in (self.rpt_connect_btn, self.rpt_plan_btn, self.rpt_run_btn,
                    self.rpt_save_btn, self.rpt_select_all_btn,
                    self.rpt_select_none_btn):
            btn.configure(state="disabled" if busy else btn.cget("state"))
        if not busy:
            self.rpt_connect_btn.configure(state="normal")
            if self.rpt_client is not None:
                self.rpt_plan_btn.configure(state="normal")
            if self.extract_plans:
                self.rpt_run_btn.configure(state="normal")
                self.rpt_select_all_btn.configure(state="normal")
                self.rpt_select_none_btn.configure(state="normal")
            if self.rpt_report_rows:
                self.rpt_save_btn.configure(state="normal")

    # -- Step 1: connect --------------------------------------------------

    def on_rpt_connect(self):
        client_id = self.rpt_id_entry.get().strip()
        client_secret = self.rpt_secret_entry.get().strip()
        if not (client_id and client_secret):
            self.rpt_set_status("Enter the Client ID and Client Secret first.")
            return
        self.rpt_log_line("Requesting a token from the Reporting API...")

        def work():
            try:
                client = ReportingClient(client_id, client_secret)
                ok, message = client.test_connection()
                if not ok:
                    self.rpt_queue.put(("error", message))
                    return
                self.rpt_queue.put(("log", message))
                store = ReportStore(default_store_path())

                def finish():
                    self.rpt_client = client
                    self.rpt_store = store
                    self.rpt_set_status("Connected. Plan an extract.")
                    self._rpt_refresh_store_label()
                    self._persist_reporting_settings()
                self.rpt_queue.put(("done", finish))
            except Exception as exc:
                self.rpt_queue.put(("error", str(exc)))

        self._rpt_start_worker(work)

    # -- Step 2: plan (no network calls) ----------------------------------

    def on_rpt_plan(self):
        entities = self._rpt_selected_entities()
        if not entities:
            self.rpt_set_status("Select at least one entity.")
            return
        if self.rpt_store is None:
            self.rpt_set_status("Connect first.")
            return
        period = self._rpt_period()
        self.extract_plans = []
        self.rpt_report_rows = []
        self.rpt_save_btn.configure(state="disabled")
        self._rpt_clear_tree()
        self.rpt_log_line(f"Planning extract for '{period}': "
                          + ", ".join(entities))
        self._persist_reporting_settings()

        def work():
            try:
                plans = report_engine.plan_extract(
                    self.rpt_store, entities, period,
                    on_progress=lambda ev: self.rpt_queue.put(("progress", ev)),
                    should_cancel=self.rpt_cancel_event.is_set)

                def finish():
                    self.extract_plans = plans
                    self._rpt_populate_tree(plans)
                    counts = report_engine.summarize(plans)
                    self.rpt_set_status(
                        self._rpt_summary_text(counts, planned=True))
                    self.rpt_log_line(
                        "Plan complete (no API calls made). Review, then "
                        "'Run Extract'.")
                self.rpt_queue.put(("done", finish))
            except Exception as exc:
                self.rpt_queue.put(("error", str(exc)))

        self._rpt_start_worker(work)

    # -- Step 3: run the extract -----------------------------------------

    def on_rpt_run(self):
        to_run = [p for p in self.extract_plans if p.include and p.writable]
        if not to_run:
            self.rpt_set_status("No entities selected to extract.")
            return
        started_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        self.rpt_log_line(f"Extracting {len(to_run)} entity set(s)...")

        def work():
            try:
                report_rows = report_engine.run_extract(
                    self.rpt_client, self.rpt_store, self.extract_plans,
                    on_progress=lambda ev: self.rpt_queue.put(("progress", ev)),
                    should_cancel=self.rpt_cancel_event.is_set,
                    started_at=started_at)

                def finish():
                    self.rpt_report_rows = report_rows
                    self._rpt_refresh_tree_statuses()
                    counts = report_engine.summarize(self.extract_plans)
                    self.rpt_set_status(
                        self._rpt_summary_text(counts, planned=False))
                    for plan in self.extract_plans:
                        if plan.date_range:
                            self.rpt_log_line(
                                f"  {plan.entity}: server window "
                                f"{plan.date_range}")
                    self.rpt_log_line("Extract complete.")
                    self._rpt_refresh_store_label()
                    self.rpt_save_btn.configure(state="normal")
                self.rpt_queue.put(("done", finish))
            except Exception as exc:
                self.rpt_queue.put(("error", str(exc)))

        self._rpt_start_worker(work)

    def on_rpt_cancel(self):
        self.rpt_cancel_event.set()
        self.rpt_set_status("Cancelling...")
        self.rpt_log_line("Cancel requested - stopping after current entity.")

    # -- Step 4: save report ---------------------------------------------

    def on_rpt_save_report(self):
        rows = (self.rpt_report_rows
                or [p.to_report_row() for p in self.extract_plans])
        if not rows:
            self.rpt_set_status("Nothing to save yet.")
            return
        default = (f"reporting_extract_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile=default,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        report_engine.write_report(rows, path,
                                   fieldnames=REPORTING_REPORT_FIELDNAMES)
        self.rpt_log_line(f"Report saved to: {path}")
        self.rpt_set_status(f"Report saved to {path}")

    # -- Reporting tree helpers ------------------------------------------

    def _rpt_clear_tree(self):
        self.rpt_tree.delete(*self.rpt_tree.get_children())
        self.rpt_tree_item_to_plan = {}

    def _rpt_row_tag(self, plan):
        if plan.status == STATUS_RPT_SKIPPED:
            return "skip"
        if plan.status == STATUS_RPT_FAILED:
            return "fail"
        if "exceeds" in (plan.notes or ""):
            return "low"      # will be throttled - worth flagging
        return ""

    def _rpt_plan_values(self, plan):
        check = CHECK_ON if (plan.include and plan.writable) else CHECK_OFF
        if not plan.writable:
            check = ""
        return (check, plan.entity, plan.mode,
                plan.reporting_period or "(n/a)", plan.rows or "", plan.status)

    def _rpt_populate_tree(self, plans):
        self._rpt_clear_tree()
        for plan in plans:
            tag = self._rpt_row_tag(plan)
            iid = self.rpt_tree.insert("", "end",
                                       values=self._rpt_plan_values(plan),
                                       tags=(tag,) if tag else ())
            self.rpt_tree_item_to_plan[iid] = plan

    def _rpt_refresh_tree_statuses(self):
        for iid, plan in self.rpt_tree_item_to_plan.items():
            tag = self._rpt_row_tag(plan)
            self.rpt_tree.item(iid, values=self._rpt_plan_values(plan),
                               tags=(tag,) if tag else ())

    def _rpt_on_tree_click(self, event):
        if self.rpt_tree.identify("region", event.x, event.y) != "cell":
            return
        if self.rpt_tree.identify_column(event.x) != "#1":
            return
        iid = self.rpt_tree.identify_row(event.y)
        plan = self.rpt_tree_item_to_plan.get(iid)
        if not plan or not plan.writable:
            return
        plan.include = not plan.include
        self.rpt_tree.set(iid, "include",
                          CHECK_ON if plan.include else CHECK_OFF)

    def _rpt_set_all_includes(self, value):
        for iid, plan in self.rpt_tree_item_to_plan.items():
            if plan.writable:
                plan.include = value
                self.rpt_tree.set(iid, "include",
                                  CHECK_ON if value else CHECK_OFF)

    def _rpt_summary_text(self, counts, planned):
        parts = [f"planned={counts.get(STATUS_RPT_PENDING, 0)}"]
        if not planned:
            parts = [f"extracted={counts.get(STATUS_RPT_EXTRACTED, 0)}",
                     f"pending={counts.get(STATUS_RPT_PENDING, 0)}"]
        parts.append(f"skipped={counts.get(STATUS_RPT_SKIPPED, 0)}")
        parts.append(f"failed={counts.get(STATUS_RPT_FAILED, 0)}")
        if not planned:
            total_rows = sum(p.rows for p in self.extract_plans)
            parts.append(f"rows={total_rows}")
        label = "Planned" if planned else "Done"
        return f"{label}:  " + "   ".join(parts)

    # ====================================================================
    # Dashboards tab
    # ====================================================================

    def _build_dashboard_tab(self, parent):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(3, weight=1)

        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        ctk.CTkLabel(header, text="Dashboards",
                     font=ctk.CTkFont(size=20, weight="bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(header,
                     text="build a shareable HTML dashboard from the local store",
                     font=ctk.CTkFont(size=12),
                     text_color=TEXT_MUTED).pack(side="left", padx=(12, 0),
                                                 pady=(4, 0))

        card = self._card(parent)
        card.grid(row=1, column=0, padx=16, pady=(6, 6), sticky="ew")
        card.grid_columnconfigure(1, weight=1)
        self._section_title(card, "Dashboard options").grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")
        self.dash_title_entry = self._labeled_entry(card, "Title", 1)
        self.dash_title_entry.insert(0, "Skynamo Dashboard")
        self.dash_label_entry = self._labeled_entry(
            card, "Period label (optional)", 2)
        ctk.CTkLabel(card,
                     text="Reads only the local store - no API calls, so this "
                          "is free to rebuild as often as you like. The result "
                          "is one self-contained .html file you can email.",
                     anchor="w", justify="left", wraplength=760,
                     text_color=TEXT_MUTED).grid(
            row=3, column=0, columnspan=2, padx=14, pady=(2, 14), sticky="ew")

        actions = self._card(parent)
        actions.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        self.dash_build_btn = self._button(
            actions, "Build Dashboard", self.on_dash_build,
            fg_color=GREEN, hover_color=GREEN_HOVER)
        self.dash_build_btn.pack(side="left", padx=(12, 6), pady=10)
        self.dash_open_btn = self._button(
            actions, "Open in Browser", self.on_dash_open, state="disabled",
            fg_color=FIELD, hover_color=BORDER)
        self.dash_open_btn.pack(side="left", padx=6, pady=10)

        info = self._card(parent)
        info.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
        info.grid_columnconfigure(0, weight=1)
        info.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(info, text="Store contents", anchor="w",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=TEXT).grid(row=0, column=0, padx=14,
                                           pady=(12, 4), sticky="w")
        self.dash_info = ctk.CTkTextbox(
            info, fg_color=TABLE_BG, text_color=TEXT_MUTED, corner_radius=10,
            border_width=1, border_color=BORDER,
            font=ctk.CTkFont(family="Consolas", size=12))
        self.dash_info.grid(row=1, column=0, padx=14, pady=(0, 6), sticky="nsew")
        self._button(info, "Refresh", self.refresh_dash_info, width=110,
                     fg_color=FIELD, hover_color=BORDER).grid(
            row=2, column=0, padx=14, pady=(0, 14), sticky="w")

        bottom = self._card(parent)
        bottom.grid(row=4, column=0, padx=16, pady=(6, 14), sticky="ew")
        bottom.grid_columnconfigure(0, weight=1)
        self.dash_status_label = ctk.CTkLabel(bottom, text="Ready.", anchor="w",
                                             text_color=TEXT)
        self.dash_status_label.grid(row=0, column=0, padx=14, pady=(12, 12),
                                    sticky="ew")

        self.refresh_dash_info()

    def refresh_dash_info(self):
        """Show what the store holds, so an empty dashboard is never a surprise."""
        self.dash_info.delete("1.0", "end")
        path = default_store_path()
        if self.rpt_store is None and not os.path.exists(path):
            self.dash_info.insert(
                "end",
                "No local store yet.\n\n"
                "Go to Reporting, connect with your Reporting API\n"
                "client credentials and run an extract first - the dashboard\n"
                "is built from whatever that puts in the store.\n\n"
                f"Store will be created at:\n  {path}\n")
            return
        try:
            store = self.rpt_store or ReportStore(path)
            counts = store.counts()
            runs = store.last_runs()
            if self.rpt_store is None:
                store.close()
        except Exception as exc:
            self.dash_info.insert("end", f"Could not open the store: {exc}\n")
            return

        lines = [f"Store: {path}", ""]
        live = {t: n for t, n in sorted(counts.items()) if n}
        if live:
            lines.append("Rows:")
            width = max(len(t) for t in live)
            for table, n in live.items():
                lines.append(f"  {table.ljust(width)}  {n:>8,}")
        else:
            lines.append("Rows: (store is empty - run an extract first)")
        if runs:
            lines += ["", "Last extract per entity:"]
            width = max(len(e) for e in runs)
            for entity, run in sorted(runs.items()):
                lines.append(
                    f"  {entity.ljust(width)}  {run['started_at'] or '-'}  "
                    f"{run['mode']}  rows={run['rows']}  "
                    f"window={run['date_range'] or '-'}")
        self.dash_info.insert("end", "\n".join(lines) + "\n")

    def on_dash_build(self):
        path = default_store_path()
        if self.rpt_store is None and not os.path.exists(path):
            self.dash_status_label.configure(
                text="No store yet - run an extract in Reporting first.")
            return
        title = self.dash_title_entry.get().strip() or "Skynamo Dashboard"
        period_label = self.dash_label_entry.get().strip()
        default = (f"skynamo_dashboard_"
                   f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.html")
        out_path = filedialog.asksaveasfilename(
            defaultextension=".html", initialfile=default,
            filetypes=[("HTML files", "*.html"), ("All files", "*.*")])
        if not out_path:
            return
        try:
            store = self.rpt_store or ReportStore(path)
            build_dashboard(store, out_path, title=title,
                            period_label=period_label)
            if self.rpt_store is None:
                store.close()
        except Exception as exc:
            self.dash_status_label.configure(text=f"Build failed: {exc}")
            return
        self.dash_last_path = out_path
        self.dash_open_btn.configure(state="normal")
        self.dash_status_label.configure(text=f"Dashboard written to {out_path}")

    def on_dash_open(self):
        if not self.dash_last_path:
            return
        webbrowser.open(f"file:///{self.dash_last_path.replace(os.sep, '/')}")
        self.dash_status_label.configure(
            text=f"Opened {self.dash_last_path} in your browser.")


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()

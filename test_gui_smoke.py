"""Construct the GUI, pump the event loop briefly, then close it.
Verifies the whole widget tree builds without error (no real interaction).

Both the store path and the saved config are redirected, so this test never
reads or creates anything in the real %APPDATA% and gives the same result on a
clean machine as on one that has already run an extract and saved its
preferences. Asserting a widget's default against whatever the developer last
ticked would fail on their machine and pass in CI, or the reverse.
"""

import json
import os
import shutil
import tempfile

import gui
from skynamo_geo.report_store import ReportStore
from skynamo_geo.reporting_config import REPORTING_ENTITIES

tmp = tempfile.mkdtemp(prefix="skynamo_gui_smoke_")
real_default_store_path = gui.default_store_path
real_load_config = gui.settings.load_config
real_save_config = gui.settings.save_config
real_config_dir = gui.settings._config_dir
real_keyring = gui.settings.keyring
# A config that round-trips like the real file, held in memory.
disk = {"cfg": {}}
def fake_load():
    return json.loads(json.dumps(disk["cfg"]))
def fake_save(cfg):
    disk["cfg"] = json.loads(json.dumps(cfg))
    return "config.json"
try:
    # The startup scrub looks in the data folder; keep it out of %APPDATA%.
    gui.settings._config_dir = lambda: os.path.join(tmp, "appdata")
    gui.settings.keyring = None       # never touch the real Credential Manager
    gui.settings.save_config = fake_save
    # ---- Part 1: no store, no saved config ------------------------------
    missing = os.path.join(tmp, "does_not_exist", "reporting.db")
    gui.default_store_path = lambda: missing
    gui.settings.load_config = fake_load

    app = gui.App()
    app.update_idletasks()
    app.update()

    # All five tabs build
    assert app.tabview.tab("Customer Geolocation") is not None
    assert app.tabview.tab("Product Images") is not None
    assert app.tabview.tab("Manage Images") is not None
    assert app.tabview.tab("Reporting") is not None
    assert app.tabview.tab("Dashboards") is not None
    assert app.tabview.tab("Route Planning") is not None
    # Route Planning: nothing to plan or save until data is loaded
    for btn in (app.route_plan_btn, app.route_map_btn, app.route_csv_btn,
                app.route_open_btn, app.route_cancel_btn):
        assert btn.cget("state") == "disabled"
    assert app.route_connect_btn.cget("state") == "normal"
    # the default week starts on a Monday
    from datetime import date as _date
    assert _date.fromisoformat(app.route_start_entry.get()).weekday() == 0
    # Geolocation tab: key widgets exist and start disabled
    assert app.preview_btn.cget("state") == "disabled"
    assert app.write_btn.cget("state") == "disabled"
    assert app.cancel_btn.cget("state") == "disabled"
    assert app.tree is not None
    # Product Images tab: key widgets exist and start disabled
    assert app.img_preview_btn.cget("state") == "disabled"
    assert app.img_upload_btn.cget("state") == "disabled"
    assert app.img_cancel_btn.cget("state") == "disabled"
    assert app.img_tree is not None
    assert app.img_replace_var.get() is False   # replace mode off by default
    assert app.img_move_var.get() is False      # filing is opt-in
    assert app.img_shrink_var.get() is True     # shrinking is on by default
    # Manage Images tab: key widgets exist and start disabled
    assert app.mgmt_delete_btn.cget("state") == "disabled"
    assert app.mgmt_cancel_btn.cget("state") == "disabled"
    assert app.mgmt_tree is not None
    # Reporting tab: key widgets exist and start disabled
    assert app.rpt_plan_btn.cget("state") == "disabled"
    assert app.rpt_run_btn.cget("state") == "disabled"
    assert app.rpt_cancel_btn.cget("state") == "disabled"
    assert app.rpt_tree is not None
    # every registry entity gets a checkbox, and the rate-limit hint is rendered
    assert set(app.rpt_entity_vars) == set(REPORTING_ENTITIES)
    assert "allows" in app.rpt_hint_label.cget("text")
    # Dashboards tab: build available, open disabled until something is built
    assert app.dash_build_btn.cget("state") == "normal"
    assert app.dash_open_btn.cget("state") == "disabled"
    # with no store, both panels say so and point at the Reporting section
    assert "Go to Reporting" in app.dash_info.get("1.0", "end")
    assert "created on the first extract" in app.rpt_store_label.cget("text")
    # ...and nothing was created just to render those labels
    assert not os.path.exists(missing), "must not create the store to render"

    # ---- Part 2: a store that already has rows --------------------------
    # Re-point the path and re-render on the same app (one Tk root; creating a
    # second is needlessly fragile).
    seeded = os.path.join(tmp, "seeded.db")
    store = ReportStore(seeded)
    store.upsert_entity("products", [
        {"product_id": "p1", "name": "Widget", "code": "W1"}])
    store.record_run("products", "", "full", 1, "2026-08-01..2026-08-31",
                     "extracted", started_at="2026-08-27T09:00:00")
    store.close()
    gui.default_store_path = lambda: seeded

    app.refresh_dash_info()
    app._rpt_refresh_store_label()
    app.update_idletasks()

    info = app.dash_info.get("1.0", "end")
    assert "products" in info and "Last extract per entity" in info, info
    assert "Go to Reporting" not in info, "should not nag when a store exists"
    assert "products=1" in app.rpt_store_label.cget("text"), \
        app.rpt_store_label.cget("text")
    # ---- Part 3: a saved config is honoured -----------------------------
    # Reload settings into the same app; a second Tk root is needlessly fragile.
    # It was saved by an older version, so it carries the instance name in the
    # clear - as a setting, and as the key of the remembered start points.
    disk["cfg"] = {
        "instance_name": "acme",
        "route_reps": {"acme": {"7": {"address": "1 Main Rd", "include": True,
                                      "lat": -26.1, "lng": 28.0}}},
        "image_replace_existing": True,
        "image_move_processed": True,
        "image_shrink_large": False,
        "route_options": {"n_days": "4", "max_stops": "9",
                          "weekdays": [0, 1, 2, 3, 5],
                          "holidays": "2026-12-25", "count_any_rep": True},
    }
    app._load_saved_settings()
    app.update_idletasks()
    assert app.img_replace_var.get() is True
    assert app.img_move_var.get() is True
    assert app.img_shrink_var.get() is False, "a saved opt-out is kept"
    # The instance name is never loaded back...
    for entry in (app.instance_entry, app.img_instance_entry,
                  app.route_instance_entry):
        assert entry.get() == "", entry.get()
    # ...and the startup scrub took it off the disk, keeping the start points
    # under a fingerprint that the same name finds again.
    assert "acme" not in json.dumps(disk["cfg"]), disk["cfg"]
    key = gui.settings.instance_key("ACME ")
    assert disk["cfg"]["route_reps"][key]["7"]["address"] == "1 Main Rd"
    assert gui.settings.is_instance_key(key)
    assert app.route_days_entry.get() == "4"
    assert app.route_stops_entry.get() == "9"
    assert [v.get() for v in app.route_weekday_vars] ==         [True, True, True, True, False, True, False]
    assert app.route_holidays_entry.get() == "2026-12-25"
    assert app.route_anyrep_var.get() is True
    # the form reads back into valid options
    options, err = app._route_options()
    assert err == "" and options.n_days == 4 and options.max_stops == 9

    # ---- Part 4: saving never writes the instance name -------------------
    app.remember_var.set(True)
    for entry in (app.instance_entry, app.img_instance_entry,
                  app.route_instance_entry):
        entry.insert(0, "acme")
    app.route_instance = "acme"
    # what Connect would have set; saving files the reps under this same key
    app.route_instance_key = gui.settings.instance_key("acme")
    rep_entry = gui.ctk.CTkEntry(app)
    rep_entry.insert(0, "2 Side Rd")
    app.route_rep_rows = {7: {"name": "Rep", "var": gui.ctk.BooleanVar(value=True),
                              "entry": rep_entry, "status": None}}
    app._persist_settings()
    app._persist_image_settings()
    app._persist_route_settings()
    assert "acme" not in json.dumps(disk["cfg"]).lower(), disk["cfg"]
    # the start point is still remembered, under the same fingerprint
    assert disk["cfg"]["route_reps"][key]["7"]["address"] == "2 Side Rd"
    # ...the key Connect read them under, never one recomputed at save time:
    # a salt that changed in between would file them where nothing looks
    app.route_instance_key = "i-00000000000000aa"
    app._persist_route_settings()
    assert disk["cfg"]["route_reps"]["i-00000000000000aa"]["7"]["address"] \
        == "2 Side Rd"

    # ---- Part 5: Preview checks every customer before any geocoding ------
    import time as _time
    from skynamo_geo.config import ROLE_STREET, STATUS_SKIPPED_NO_ADDRESS
    from skynamo_geo.geocoder import GeocodeResult

    order = []

    class RecordingGeocoder:
        def validate(self, country=None):
            order.append("validate")

        def geocode(self, query, country=None):
            order.append(f"geocode:{query.text}")
            return GeocodeResult(-33.9, 18.4, "OSM_BUILDING", query.text, False)

    real_verify = gui.engine.verify_customers

    def recording_verify(*args, **kwargs):
        result = real_verify(*args, **kwargs)
        order.append("check-done")
        return result

    def run_preview():
        app.on_preview()
        deadline = _time.monotonic() + 20
        while app.worker.is_alive() or app.cancel_btn.cget("state") == "normal":
            assert _time.monotonic() < deadline, "preview never finished"
            app.update()
            _time.sleep(0.02)
        app.update()

    def field_customer(cid, street, loc=None):
        c = {"id": cid, "name": f"C{cid}", "code": f"K{cid}",
             "custom_fields": [{"name": "Street", "value": street}]}
        if loc:
            c["location"] = loc
        return c

    gui.engine.verify_customers = recording_verify
    try:
        app.customers = [
            field_customer(1, "1 Main Rd"),
            field_customer(2, ""),                                    # no address
            field_customer(3, "2 Side Rd", {"latitude": -33.9, "longitude": 18.4}),
        ]
        app.replace_var.set(False)
        app._populate_fields()
        app.field_vars["Street"].set(True)
        app.field_role_vars["Street"].set(gui.ROLE_LABEL_BY_KEY[ROLE_STREET])
        from skynamo_geo.geocode_cache import CachedGeocoder, GeocodeCache
        smoke_cache = GeocodeCache(os.path.join(tmp, "geocode_cache.db"))
        app.geocoder = CachedGeocoder(RecordingGeocoder(), smoke_cache)
        run_preview()
        # the whole check finished before OpenStreetMap was contacted at all,
        # and only the one customer that needs a pin was looked up
        assert order == ["check-done", "validate", "geocode:1 Main Rd"], order
        log_text = app.log._text.get("1.0", "end")
        assert "0 answered from the lookup cache" in log_text, log_text

        # Preview again (as after a cancel): the answer comes from the cache on
        # this PC - only the live "can we reach it?" check goes out
        order.clear()
        run_preview()
        assert order == ["check-done", "validate"], order
        assert [p.customer_id for p in app.plans] == [1]
        assert app.plans[0].result.from_cache is True
        assert "1 answered from the lookup cache" in \
            app.log._text.get("1.0", "end")
        order[:] = ["check-done", "validate", "geocode:1 Main Rd"]
        # the preview table holds what was geocoded; the left-out customers
        # are in the report with their reasons, not in the table
        assert [p.customer_id for p in app.plans] == [1]
        assert len(app.tree.get_children()) == 1
        assert {p.customer_id for p in app.omitted} == {2, 3}
        assert app.save_btn.cget("state") == "normal"
        assert "Preview" in app.status_label.cget("text"), \
            app.status_label.cget("text")

        # Nothing left to look up: OpenStreetMap is never contacted - the
        # geocoder is not even created
        order.clear()
        app.customers = [field_customer(2, "")]
        app.geocoder = None

        class MustNotBuild:
            def __init__(self):
                raise AssertionError("geocoder created with nothing to geocode")

        real_nominatim = gui.NominatimGeocoder
        gui.NominatimGeocoder = MustNotBuild
        try:
            run_preview()
        finally:
            gui.NominatimGeocoder = real_nominatim
        assert order == ["check-done"], order
        assert app.geocoder is None and app.plans == []
        assert [p.status for p in app.omitted] == [STATUS_SKIPPED_NO_ADDRESS]
        assert "ERROR" not in app.log._text.get("1.0", "end")
        smoke_cache.close()             # so the temp folder can be removed
    finally:
        gui.engine.verify_customers = real_verify

    # ---- Part 6: switching sections re-lays nothing out ------------------
    # Switching used to take up to ~0.6 s: the rail sized itself to its
    # widest (bold) label, so selecting a long name narrowed the content area
    # and every widget on the page was resized and redrawn.
    app.geometry("1200x820")
    app.update()
    events = []
    recording = {"on": True}
    # Never unbind this: tkinter's unbind() can drop every <Configure>
    # handler on the window, CTk's own and the app's rescale detector too.
    app.bind("<Configure>", lambda e: recording["on"] and events.append(
        str(e.widget)), add="+")
    rail = app.tabview._rail
    rail_width = rail.winfo_width()
    names = ["Customer Geolocation", "Route Planning", "Product Images",
             "Manage Images", "Reporting", "Dashboards"]
    for _round in range(2):
        for name in names:
            events.clear()
            app.tabview.set(name)
            app.update()
            assert app.tabview.get() == name
            assert rail.winfo_width() == rail_width, \
                f"the rail changed width on {name}"
            content = [w for w in events if ".!ctkframe2" in w]
            assert not content, f"{name}: {len(content)} content resizes"
    recording["on"] = False

    # A field on a page you cannot see never keeps the keyboard focus.
    app.tabview.set("Product Images")
    app.update()
    app.instance_entry.focus_force()       # Customer Geolocation's field
    app.update()
    focus = app.focus_get()
    assert focus is None or \
        app.tabview._page_of(focus) in (None, "Product Images"), focus

    # Only the window's own size changes re-wrap labels; a child's resize
    # (thousands per switch or monitor change) is ignored.
    class Ev:
        widget = app.tabview
    app._rewrap_pending = None
    app._on_window_configure(Ev())
    assert app._rewrap_pending is None
    assert app._wrapped_labels, "the long status labels wrap"

    # ---- Part 7: a monitor change redraws each widget once, correctly ----
    from customtkinter import ScalingTracker
    draws = {"n": 0}
    real_draw = gui.ctk.CTkFrame._draw

    def counting_draw(self, *a, **kw):
        draws["n"] += 1
        return real_draw(self, *a, **kw)

    real_get_dpi = ScalingTracker.__dict__["get_window_dpi_scaling"]

    def rescale_to(scale):
        # CTk polls the monitor's real DPI every 100 ms; left alone it sees
        # the forced scale disagree with this monitor and rescales again.
        ScalingTracker.get_window_dpi_scaling = classmethod(
            lambda cls, window: scale)
        ScalingTracker.window_dpi_scaling_dict[app] = scale
        app.block_update_dimensions_event()
        ScalingTracker.update_scaling_callbacks_for_window(app)
        app.unblock_update_dimensions_event()
        # CTk's rescale draws each widget once itself; count only what the
        # settling layout draws after it (that was ~3 per widget).
        draws["n"] = 0
        deadline = gui.time.monotonic() + 15
        while gui._rescaling.is_set() and gui.time.monotonic() < deadline:
            app.update()
            gui.time.sleep(0.005)

    def mis_sized():
        wrong = []

        def walk(widget):
            for child in widget.winfo_children():
                if (isinstance(child, gui.ctk.CTkBaseClass)
                        and child.winfo_ismapped()
                        and abs(child._apply_widget_scaling(
                            child._current_width) - child.winfo_width()) > 2):
                    wrong.append(str(child))
                walk(child)
        walk(app)
        return wrong

    real_scale = ScalingTracker.window_dpi_scaling_dict[app]
    other = 1.0 if real_scale != 1.0 else 1.25
    gui.ctk.CTkFrame._draw = counting_draw
    try:
        rescale_to(other)
    finally:
        gui.ctk.CTkFrame._draw = real_draw
    assert not gui._rescaling.is_set(), "the rescale never settled"
    assert gui._redraw_after_rescale == {}, "widgets left undrawn"
    assert mis_sized() == [], mis_sized()[:3]
    # Each frame drew about once - before, ~3 times as the layout settled.
    n_frames = 0

    def count_frames(widget):
        global n_frames
        for child in widget.winfo_children():
            if isinstance(child, gui.ctk.CTkFrame):
                n_frames += 1
            count_frames(child)
    count_frames(app)
    assert draws["n"] <= n_frames, (draws["n"], n_frames)
    # ...and once it is over, everything behaves normally again
    rescale_to(real_scale)
    ScalingTracker.get_window_dpi_scaling = real_get_dpi
    assert not gui._rescaling.is_set() and mis_sized() == []

    # ---- Part 8: out of API calls -> ask for another key, mid-upload -----
    import queue as _queue

    class KeyClient:
        def __init__(self):
            self.tried = []

        def try_api_key(self, key):
            self.tried.append(key)
            return key == "good-key", "Authentication failed."

    app.img_client = KeyClient()
    app.img_cancel_event.clear()
    result = {}
    worker = gui.threading.Thread(
        target=lambda: result.setdefault("renewed", app._img_renew_key()))
    worker.start()
    answers = ["typo-key", "good-key"]

    def reply_empty(reply):
        return reply.empty()
    asked = 0
    deadline = gui.time.monotonic() + 10
    while worker.is_alive() and gui.time.monotonic() < deadline:
        try:
            kind, payload = app.img_queue.get(timeout=0.05)
        except _queue.Empty:
            app.update()
            continue
        if kind == "ask-key":
            asked += 1
            app._img_ask_for_key(*payload)
            app.update()
            dialog = app._img_key_dialog
            assert dialog is not None and dialog.winfo_exists()
            if asked == 1:
                assert "daily call limit" in payload[0]
                dialog.go()                     # an empty box: still open
                app.update()
                assert app._img_key_dialog is dialog and dialog.winfo_exists()
                assert reply_empty(payload[1])
            else:
                assert "did not work" in payload[0], payload[0]
            dialog.entry.insert(0, answers.pop(0))
            dialog.go()
            app.update()
            assert app._img_key_dialog is None
        elif kind == "key-ok":
            app.img_queue.put((kind, payload))
            break
    worker.join(2)
    assert result.get("renewed") is True, result
    assert app.img_client.tried == ["typo-key", "good-key"]
    # the accepted key goes into the field Connect reads (memory only)
    app.img_queue.put(("done", lambda: None))
    app._img_poll_queue()
    assert app.img_skynamo_entry.get() == "good-key"
    assert "good-key" not in json.dumps(disk["cfg"]), "a key reached disk"

    # Cancel while the dialog is open answers "stop" and closes it.
    reply = _queue.Queue()
    app._img_ask_for_key("limit", reply)
    app.update()
    app.on_img_cancel()
    assert reply.get_nowait() == "" and app._img_key_dialog is None
    app.img_cancel_event.clear()
    app.img_client = None

    app.destroy()
finally:
    gui.default_store_path = real_default_store_path
    gui.settings.load_config = real_load_config
    gui.settings.save_config = real_save_config
    gui.settings._config_dir = real_config_dir
    gui.settings.keyring = real_keyring
    gui.settings._session_salts.clear()
    shutil.rmtree(tmp, ignore_errors=True)

print("GUI smoke test passed")

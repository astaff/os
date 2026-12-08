/*
 * screen-record-picker: Wayland layer-shell screen/region picker for niri.
 *
 * Matches niri's built-in screenshot UI behavior:
 *   - Space / Enter : record the full screen (hovered/focused monitor)
 *   - Drag (LMB)    : draw a crop rectangle; release to record that crop
 *   - Z             : toggle auto-zoom (follows mouse clicks & typing)
 *   - Esc / RMB     : cancel (exit 1)
 *
 * Outputs one line to stdout on selection:
 *   output <CONNECTOR> <AUTOZOOM_0_OR_1>
 *   region <CONNECTOR> <REL_X> <REL_Y> <WIDTH> <HEIGHT> <AUTOZOOM_0_OR_1>
 */
#include <gtk/gtk.h>
#include <gtk4-layer-shell.h>
#include <pango/pangocairo.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct AppState AppState;

typedef struct {
    AppState *app;
    GtkWidget *window;
    GtkWidget *drawing_area;
    GdkMonitor *monitor;
    char *connector;
} MonitorOverlay;

struct AppState {
    GtkApplication *gtk_app;
    GPtrArray *overlays;
    const char *initial_focused_output;
    MonitorOverlay *active_overlay;
    bool autozoom;

    bool dragging;
    MonitorOverlay *drag_overlay;
    double start_x;
    double start_y;
    double curr_x;
    double curr_y;

    bool decided;
    int exit_code;
};

static void redraw_all(AppState *app) {
    for (guint i = 0; i < app->overlays->len; i++) {
        MonitorOverlay *ov = g_ptr_array_index(app->overlays, i);
        if (ov->drawing_area) {
            gtk_widget_queue_draw(ov->drawing_area);
        }
    }
}

static void finish_picker(AppState *app, int exit_code) {
    if (app->decided) {
        return;
    }
    app->decided = true;
    app->exit_code = exit_code;

    for (guint i = 0; i < app->overlays->len; i++) {
        MonitorOverlay *ov = g_ptr_array_index(app->overlays, i);
        if (ov->window) {
            gtk_window_destroy(GTK_WINDOW(ov->window));
            ov->window = NULL;
            ov->drawing_area = NULL;
        }
    }
    g_application_quit(G_APPLICATION(app->gtk_app));
}

static void rounded_rect(cairo_t *cr, double x, double y, double w, double h, double r) {
    if (r > w / 2.0) r = w / 2.0;
    if (r > h / 2.0) r = h / 2.0;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -M_PI / 2.0, 0.0);
    cairo_arc(cr, x + w - r, y + h - r, r, 0.0, M_PI / 2.0);
    cairo_arc(cr, x + r, y + h - r, r, M_PI / 2.0, M_PI);
    cairo_arc(cr, x + r, y + r, r, M_PI, 3.0 * M_PI / 2.0);
    cairo_close_path(cr);
}

static void draw_caption(cairo_t *cr, int width, int height, bool autozoom) {
    PangoLayout *layout = pango_cairo_create_layout(cr);
    PangoFontDescription *desc = pango_font_description_from_string("sans 14px");
    pango_layout_set_font_description(layout, desc);
    pango_font_description_free(desc);

    pango_layout_set_alignment(layout, PANGO_ALIGN_CENTER);
    pango_layout_set_spacing(layout, 6 * PANGO_SCALE);
    if (autozoom) {
        pango_layout_set_markup(
            layout,
            "Press <span face='monospace' bgcolor='#2C2C2C'> Space </span> to record the screen, or drag to select a region.\n"
            "Press <span face='monospace' bgcolor='#2C2C2C'> Z </span> Auto-Zoom: <span fgcolor='#7fc8ff'><b>ON</b></span>   ·   "
            "<span face='monospace' bgcolor='#2C2C2C'> Esc </span> to cancel.",
            -1
        );
    } else {
        pango_layout_set_markup(
            layout,
            "Press <span face='monospace' bgcolor='#2C2C2C'> Space </span> to record the screen, or drag to select a region.\n"
            "Press <span face='monospace' bgcolor='#2C2C2C'> Z </span> Auto-Zoom: <span fgcolor='#999999'>OFF</span>   ·   "
            "<span face='monospace' bgcolor='#2C2C2C'> Esc </span> to cancel.",
            -1
        );
    }

    int text_w = 0, text_h = 0;
    pango_layout_get_pixel_size(layout, &text_w, &text_h);

    double pad_x = 22.0;
    double pad_y = 14.0;
    double box_w = text_w + pad_x * 2.0;
    double box_h = text_h + pad_y * 2.0;
    double box_x = floor((width - box_w) / 2.0);
    double box_y = floor(height - box_h - 48.0);
    if (box_y < 16.0) {
        box_y = floor((height - box_h) / 2.0);
    }

    rounded_rect(cr, box_x, box_y, box_w, box_h, 12.0);
    cairo_set_source_rgba(cr, 0.10, 0.10, 0.12, 0.92);
    cairo_fill_preserve(cr);
    cairo_set_source_rgba(cr, 1.0, 1.0, 1.0, 0.16);
    cairo_set_line_width(cr, 1.0);
    cairo_stroke(cr);

    cairo_set_source_rgba(cr, 0.96, 0.96, 0.98, 1.0);
    cairo_move_to(cr, box_x + pad_x, box_y + pad_y);
    pango_cairo_show_layout(cr, layout);

    g_object_unref(layout);
}

static void draw_dim_pill(cairo_t *cr, int screen_w, int screen_h,
                          double rx, double ry, double rw, double rh) {
    char buf[64];
    snprintf(buf, sizeof(buf), "%d × %d", (int)llround(rw), (int)llround(rh));

    PangoLayout *layout = pango_cairo_create_layout(cr);
    PangoFontDescription *desc = pango_font_description_from_string("monospace 12px");
    pango_layout_set_font_description(layout, desc);
    pango_font_description_free(desc);
    pango_layout_set_text(layout, buf, -1);

    int text_w = 0, text_h = 0;
    pango_layout_get_pixel_size(layout, &text_w, &text_h);

    double pad_x = 8.0;
    double pad_y = 4.0;
    double pill_w = text_w + pad_x * 2.0;
    double pill_h = text_h + pad_y * 2.0;

    double px = rx + rw - pill_w;
    double py = ry + rh + 8.0;
    if (py + pill_h > screen_h - 8.0) {
        py = ry - pill_h - 8.0;
    }
    if (py < 8.0) {
        py = ry + 8.0;
    }
    if (px < 8.0) {
        px = 8.0;
    }
    if (px + pill_w > screen_w - 8.0) {
        px = screen_w - pill_w - 8.0;
    }

    rounded_rect(cr, px, py, pill_w, pill_h, 6.0);
    cairo_set_source_rgba(cr, 0.10, 0.10, 0.12, 0.90);
    cairo_fill_preserve(cr);
    cairo_set_source_rgba(cr, 0.50, 0.78, 1.0, 0.55);
    cairo_set_line_width(cr, 1.0);
    cairo_stroke(cr);

    cairo_set_source_rgba(cr, 0.96, 0.96, 0.98, 1.0);
    cairo_move_to(cr, px + pad_x, py + pad_y);
    pango_cairo_show_layout(cr, layout);

    g_object_unref(layout);
}

static void on_draw(GtkDrawingArea *area, cairo_t *cr, int width, int height, gpointer user_data) {
    (void)area;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;

    cairo_save(cr);
    cairo_set_operator(cr, CAIRO_OPERATOR_SOURCE);
    cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.0);
    cairo_paint(cr);
    cairo_restore(cr);

    if (app->dragging && app->drag_overlay == ov) {
        double x1 = fmin(app->start_x, app->curr_x);
        double y1 = fmin(app->start_y, app->curr_y);
        double x2 = fmax(app->start_x, app->curr_x);
        double y2 = fmax(app->start_y, app->curr_y);
        double rx = fmax(0.0, floor(x1));
        double ry = fmax(0.0, floor(y1));
        double rw = fmin((double)width, ceil(x2)) - rx;
        double rh = fmin((double)height, ceil(y2)) - ry;

        /* Dim outside the selection, leave inside crystal clear. */
        cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.50);
        cairo_rectangle(cr, 0.0, 0.0, width, height);
        if (rw > 0.0 && rh > 0.0) {
            cairo_rectangle(cr, rx + rw, ry, -rw, rh);
            cairo_set_fill_rule(cr, CAIRO_FILL_RULE_EVEN_ODD);
        }
        cairo_fill(cr);
        cairo_set_fill_rule(cr, CAIRO_FILL_RULE_WINDING);

        if (rw >= 2.0 && rh >= 2.0) {
            /* Subtle dark outer stroke + crisp light/blue inner border. */
            cairo_rectangle(cr, rx - 0.5, ry - 0.5, rw + 1.0, rh + 1.0);
            cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.65);
            cairo_set_line_width(cr, 3.0);
            cairo_stroke(cr);

            cairo_rectangle(cr, rx - 0.5, ry - 0.5, rw + 1.0, rh + 1.0);
            cairo_set_source_rgba(cr, 0.50, 0.78, 1.0, 0.98);
            cairo_set_line_width(cr, 1.5);
            cairo_stroke(cr);

            draw_dim_pill(cr, width, height, rx, ry, rw, rh);
        }
    } else if (app->dragging) {
        /* Other monitors dim evenly while dragging on one monitor. */
        cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.50);
        cairo_rectangle(cr, 0.0, 0.0, width, height);
        cairo_fill(cr);
    } else {
        /* Idle state: light dim + niri-style caption on the active monitor. */
        cairo_set_source_rgba(cr, 0.0, 0.0, 0.0, 0.28);
        cairo_rectangle(cr, 0.0, 0.0, width, height);
        cairo_fill(cr);

        if (app->active_overlay == ov) {
            draw_caption(cr, width, height, app->autozoom);
        }
    }
}

static gboolean on_key_pressed(GtkEventControllerKey *ctrl, guint keyval,
                               guint keycode, GdkModifierType state, gpointer user_data) {
    (void)ctrl;
    (void)keycode;
    (void)state;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;

    if (keyval == GDK_KEY_Escape) {
        finish_picker(app, 1);
        return TRUE;
    }

    if (keyval == GDK_KEY_z || keyval == GDK_KEY_Z) {
        app->autozoom = !app->autozoom;
        redraw_all(app);
        return TRUE;
    }

    if (keyval == GDK_KEY_space || keyval == GDK_KEY_Return || keyval == GDK_KEY_KP_Enter) {
        MonitorOverlay *target = app->active_overlay ? app->active_overlay : ov;
        if (target && target->connector && target->connector[0] != '\0') {
            printf("output %s %d\n", target->connector, app->autozoom ? 1 : 0);
            fflush(stdout);
            finish_picker(app, 0);
        } else {
            finish_picker(app, 1);
        }
        return TRUE;
    }

    return FALSE;
}

static void on_motion_enter(GtkEventControllerMotion *ctrl, double x, double y, gpointer user_data) {
    (void)ctrl;
    (void)x;
    (void)y;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;
    if (!app->dragging && app->active_overlay != ov) {
        app->active_overlay = ov;
        redraw_all(app);
    }
}

static void on_right_click(GtkGestureClick *gesture, int n_press, double x, double y, gpointer user_data) {
    (void)gesture;
    (void)n_press;
    (void)x;
    (void)y;
    MonitorOverlay *ov = user_data;
    finish_picker(ov->app, 1);
}

static void on_drag_begin(GtkGestureDrag *gesture, double start_x, double start_y, gpointer user_data) {
    (void)gesture;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;
    app->active_overlay = ov;
    app->dragging = true;
    app->drag_overlay = ov;
    app->start_x = start_x;
    app->start_y = start_y;
    app->curr_x = start_x;
    app->curr_y = start_y;
    redraw_all(app);
}

static void on_drag_update(GtkGestureDrag *gesture, double offset_x, double offset_y, gpointer user_data) {
    (void)gesture;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;
    if (!app->dragging || app->drag_overlay != ov) {
        return;
    }
    app->curr_x = app->start_x + offset_x;
    app->curr_y = app->start_y + offset_y;
    redraw_all(app);
}

static void on_drag_end(GtkGestureDrag *gesture, double offset_x, double offset_y, gpointer user_data) {
    (void)gesture;
    MonitorOverlay *ov = user_data;
    AppState *app = ov->app;
    if (!app->dragging || app->drag_overlay != ov) {
        return;
    }
    app->curr_x = app->start_x + offset_x;
    app->curr_y = app->start_y + offset_y;

    int win_w = gtk_widget_get_width(ov->drawing_area);
    int win_h = gtk_widget_get_height(ov->drawing_area);

    double x1 = fmax(0.0, fmin(app->start_x, app->curr_x));
    double y1 = fmax(0.0, fmin(app->start_y, app->curr_y));
    double x2 = fmin((double)win_w, fmax(app->start_x, app->curr_x));
    double y2 = fmin((double)win_h, fmax(app->start_y, app->curr_y));

    int rx = (int)floor(x1);
    int ry = (int)floor(y1);
    int rw = (int)ceil(x2) - rx;
    int rh = (int)ceil(y2) - ry;

    app->dragging = false;
    app->drag_overlay = NULL;

    /* Ignore tiny accidental clicks; stay open so user can drag or press Space. */
    if (rw < 4 || rh < 4) {
        redraw_all(app);
        return;
    }

    if (ov->connector && ov->connector[0] != '\0') {
        printf("region %s %d %d %d %d %d\n", ov->connector, rx, ry, rw, rh, app->autozoom ? 1 : 0);
        fflush(stdout);
        finish_picker(app, 0);
    } else {
        finish_picker(app, 1);
    }
}

static MonitorOverlay *create_overlay(AppState *app, GdkMonitor *mon, bool exclusive_keyboard) {
    MonitorOverlay *ov = g_new0(MonitorOverlay, 1);
    ov->app = app;
    ov->monitor = g_object_ref(mon);
    const char *conn = gdk_monitor_get_connector(mon);
    ov->connector = g_strdup(conn ? conn : "");

    GtkWidget *win = gtk_application_window_new(app->gtk_app);
    ov->window = win;
    gtk_window_set_decorated(GTK_WINDOW(win), FALSE);
    gtk_widget_add_css_class(win, "screen-record-overlay");

    gtk_layer_init_for_window(GTK_WINDOW(win));
    gtk_layer_set_namespace(GTK_WINDOW(win), "screen-record-picker");
    gtk_layer_set_layer(GTK_WINDOW(win), GTK_LAYER_SHELL_LAYER_OVERLAY);
    gtk_layer_set_monitor(GTK_WINDOW(win), mon);
    gtk_layer_set_exclusive_zone(GTK_WINDOW(win), -1);
    gtk_layer_set_anchor(GTK_WINDOW(win), GTK_LAYER_SHELL_EDGE_TOP, TRUE);
    gtk_layer_set_anchor(GTK_WINDOW(win), GTK_LAYER_SHELL_EDGE_BOTTOM, TRUE);
    gtk_layer_set_anchor(GTK_WINDOW(win), GTK_LAYER_SHELL_EDGE_LEFT, TRUE);
    gtk_layer_set_anchor(GTK_WINDOW(win), GTK_LAYER_SHELL_EDGE_RIGHT, TRUE);
    gtk_layer_set_keyboard_mode(
        GTK_WINDOW(win),
        exclusive_keyboard ? GTK_LAYER_SHELL_KEYBOARD_MODE_EXCLUSIVE
                           : GTK_LAYER_SHELL_KEYBOARD_MODE_ON_DEMAND
    );

    GtkWidget *area = gtk_drawing_area_new();
    ov->drawing_area = area;
    gtk_widget_set_hexpand(area, TRUE);
    gtk_widget_set_vexpand(area, TRUE);
    gtk_drawing_area_set_draw_func(GTK_DRAWING_AREA(area), on_draw, ov, NULL);

    GdkCursor *cursor = gdk_cursor_new_from_name("crosshair", NULL);
    if (cursor) {
        gtk_widget_set_cursor(area, cursor);
        g_object_unref(cursor);
    }

    gtk_window_set_child(GTK_WINDOW(win), area);

    GtkEventController *key_ctrl = gtk_event_controller_key_new();
    g_signal_connect(key_ctrl, "key-pressed", G_CALLBACK(on_key_pressed), ov);
    gtk_widget_add_controller(win, key_ctrl);

    GtkEventController *motion_ctrl = gtk_event_controller_motion_new();
    g_signal_connect(motion_ctrl, "enter", G_CALLBACK(on_motion_enter), ov);
    gtk_widget_add_controller(area, motion_ctrl);

    GtkGesture *drag = gtk_gesture_drag_new();
    gtk_gesture_single_set_button(GTK_GESTURE_SINGLE(drag), GDK_BUTTON_PRIMARY);
    g_signal_connect(drag, "drag-begin", G_CALLBACK(on_drag_begin), ov);
    g_signal_connect(drag, "drag-update", G_CALLBACK(on_drag_update), ov);
    g_signal_connect(drag, "drag-end", G_CALLBACK(on_drag_end), ov);
    gtk_widget_add_controller(area, GTK_EVENT_CONTROLLER(drag));

    GtkGesture *rclick = gtk_gesture_click_new();
    gtk_gesture_single_set_button(GTK_GESTURE_SINGLE(rclick), GDK_BUTTON_SECONDARY);
    g_signal_connect(rclick, "pressed", G_CALLBACK(on_right_click), ov);
    gtk_widget_add_controller(area, GTK_EVENT_CONTROLLER(rclick));

    return ov;
}

static void on_activate(GtkApplication *gtk_app, gpointer user_data) {
    AppState *app = user_data;
    GdkDisplay *display = gdk_display_get_default();
    if (!display) {
        finish_picker(app, 1);
        return;
    }

    GtkCssProvider *css = gtk_css_provider_new();
    gtk_css_provider_load_from_string(
        css,
        "window.screen-record-overlay { background: transparent; }"
    );
    gtk_style_context_add_provider_for_display(
        display, GTK_STYLE_PROVIDER(css), GTK_STYLE_PROVIDER_PRIORITY_APPLICATION
    );
    g_object_unref(css);

    GListModel *monitors = gdk_display_get_monitors(display);
    guint n_monitors = g_list_model_get_n_items(monitors);
    if (n_monitors == 0) {
        finish_picker(app, 1);
        return;
    }

    /* Identify which monitor should receive initial active caption + exclusive keyboard focus. */
    guint primary_idx = 0;
    if (app->initial_focused_output && app->initial_focused_output[0] != '\0') {
        for (guint i = 0; i < n_monitors; i++) {
            GdkMonitor *mon = g_list_model_get_item(monitors, i);
            const char *conn = gdk_monitor_get_connector(mon);
            bool match = (conn && strcmp(conn, app->initial_focused_output) == 0);
            g_object_unref(mon);
            if (match) {
                primary_idx = i;
                break;
            }
        }
    }

    /* Present secondary monitors first, then the primary monitor with exclusive keyboard focus. */
    for (guint i = 0; i < n_monitors; i++) {
        if (i == primary_idx) continue;
        GdkMonitor *mon = g_list_model_get_item(monitors, i);
        MonitorOverlay *ov = create_overlay(app, mon, false);
        g_object_unref(mon);
        g_ptr_array_add(app->overlays, ov);
        gtk_window_present(GTK_WINDOW(ov->window));
    }

    {
        GdkMonitor *mon = g_list_model_get_item(monitors, primary_idx);
        MonitorOverlay *ov = create_overlay(app, mon, true);
        g_object_unref(mon);
        g_ptr_array_add(app->overlays, ov);
        app->active_overlay = ov;
        gtk_window_present(GTK_WINDOW(ov->window));
    }

    (void)gtk_app;
}

static void free_overlay(gpointer data) {
    MonitorOverlay *ov = data;
    if (!ov) return;
    g_clear_object(&ov->monitor);
    g_free(ov->connector);
    g_free(ov);
}

int main(int argc, char **argv) {
    /* Use Cairo software renderer for instant startup and zero GPU shader overhead. */
    g_setenv("GSK_RENDERER", "cairo", FALSE);

    AppState app = {0};
    app.exit_code = 1;
    app.autozoom = true;
    app.overlays = g_ptr_array_new_with_free_func(free_overlay);

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--focused-output") == 0 && i + 1 < argc) {
            app.initial_focused_output = argv[++i];
        } else if (strcmp(argv[i], "--autozoom") == 0 && i + 1 < argc) {
            app.autozoom = (atoi(argv[++i]) != 0);
        }
    }

    app.gtk_app = gtk_application_new(NULL, G_APPLICATION_NON_UNIQUE);
    g_signal_connect(app.gtk_app, "activate", G_CALLBACK(on_activate), &app);
    g_application_run(G_APPLICATION(app.gtk_app), 0, NULL);

    g_object_unref(app.gtk_app);
    g_ptr_array_free(app.overlays, TRUE);
    return app.exit_code;
}

/*
 * screen-record-telemetry: Lightweight cursor + click + keystroke logger for niri.
 *
 * - Cursor (x, y) in physical output pixels via niri's org.gnome.Mutter.ScreenCast
 *   PipeWire stream (cursor-mode=2 metadata, zero buffer mapping, zero portal popup).
 * - Clicks & typing events via Linux evdev (/dev/input/event*), skipping xremap's
 *   virtual keyboard to avoid duplicate keystrokes.
 *
 * Writes newline-delimited JSON events with CLOCK_MONOTONIC timestamps relative to start:
 *   {"t":0.000,"e":"meta","output":"DP-1"}
 *   {"t":0.015,"e":"format","w":3840,"h":2160}
 *   {"t":0.120,"e":"move","x":1920,"y":1080}
 *   {"t":0.450,"e":"click","btn":272,"x":1920,"y":1080}
 *   {"t":0.820,"e":"key","code":30,"x":1920,"y":1080}
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <gio/gio.h>
#include <linux/input.h>
#include <pipewire/pipewire.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <spa/buffer/meta.h>
#include <spa/param/props.h>
#include <spa/param/video/format-utils.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define DRM_FORMAT_MOD_INVALID 0x00ffffffffffffffULL
#define MAX_EVDEV_FDS 64

static volatile sig_atomic_t g_stop = 0;

typedef struct {
    FILE *out;
    pthread_mutex_t out_mu;
    double t0;

    atomic_int has_cursor;
    atomic_int cursor_x;
    atomic_int cursor_y;

    struct pw_thread_loop *pw_loop;
    struct pw_stream *stream;
    struct spa_video_info_raw fmt;
    int last_logged_x;
    int last_logged_y;
    bool logged_format;
} Telemetry;

static double now_mono(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static void log_line(Telemetry *tm, const char *fmt_str, ...) {
    va_list ap;
    pthread_mutex_lock(&tm->out_mu);
    if (tm->out) {
        va_start(ap, fmt_str);
        vfprintf(tm->out, fmt_str, ap);
        va_end(ap);
        fflush(tm->out);
    }
    pthread_mutex_unlock(&tm->out_mu);
}

/* ── PipeWire cursor metadata consumer ─────────────────────────────────── */

static void on_param_changed(void *userdata, uint32_t id, const struct spa_pod *param) {
    Telemetry *tm = userdata;
    if (!param || id != SPA_PARAM_Format) return;
    if (spa_format_video_raw_parse(param, &tm->fmt) < 0) return;

    if (!tm->logged_format) {
        tm->logged_format = true;
        log_line(tm, "{\"t\":%.3f,\"e\":\"format\",\"w\":%u,\"h\":%u}\n",
                 now_mono() - tm->t0, tm->fmt.size.width, tm->fmt.size.height);
    }

    uint8_t buf[1024];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buf, sizeof(buf));
    const struct spa_pod *params[2];
    params[0] = spa_pod_builder_add_object(
        &b, SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
        SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Cursor),
        SPA_PARAM_META_size, SPA_POD_CHOICE_RANGE_Int(
            sizeof(struct spa_meta_cursor) + sizeof(struct spa_meta_bitmap) + 64 * 64 * 4,
            sizeof(struct spa_meta_cursor),
            sizeof(struct spa_meta_cursor) + sizeof(struct spa_meta_bitmap) + 512 * 512 * 4));
    params[1] = spa_pod_builder_add_object(
        &b, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers,
        SPA_PARAM_BUFFERS_dataType,
        SPA_POD_Int((1 << SPA_DATA_MemPtr) | (1 << SPA_DATA_MemFd) | (1 << SPA_DATA_DmaBuf)));
    pw_stream_update_params(tm->stream, params, 2);
}

static void on_process(void *userdata) {
    Telemetry *tm = userdata;
    struct pw_buffer *b = pw_stream_dequeue_buffer(tm->stream);
    if (!b) return;

    struct spa_meta_cursor *mc = spa_buffer_find_meta_data(b->buffer, SPA_META_Cursor, sizeof(*mc));
    if (mc && spa_meta_cursor_is_valid(mc)) {
        int cx = mc->position.x + mc->hotspot.x;
        int cy = mc->position.y + mc->hotspot.y;
        atomic_store(&tm->cursor_x, cx);
        atomic_store(&tm->cursor_y, cy);
        atomic_store(&tm->has_cursor, 1);

        if (cx != tm->last_logged_x || cy != tm->last_logged_y) {
            tm->last_logged_x = cx;
            tm->last_logged_y = cy;
            log_line(tm, "{\"t\":%.3f,\"e\":\"move\",\"x\":%d,\"y\":%d}\n",
                     now_mono() - tm->t0, cx, cy);
        }
    }

    pw_stream_queue_buffer(tm->stream, b);
}

static const struct pw_stream_events stream_events = {
    PW_VERSION_STREAM_EVENTS,
    .param_changed = on_param_changed,
    .process = on_process,
};

/* ── evdev click + keystroke watcher thread ────────────────────────────── */

static bool is_modifier_key(uint16_t code) {
    switch (code) {
        case KEY_LEFTSHIFT:
        case KEY_RIGHTSHIFT:
        case KEY_LEFTCTRL:
        case KEY_RIGHTCTRL:
        case KEY_LEFTALT:
        case KEY_RIGHTALT:
        case KEY_LEFTMETA:
        case KEY_RIGHTMETA:
        case KEY_CAPSLOCK:
        case KEY_NUMLOCK:
            return true;
        default:
            return false;
    }
}

static bool has_ev_key(int fd) {
    unsigned long bits[(EV_MAX + 8 * sizeof(unsigned long) - 1) / (8 * sizeof(unsigned long))] = {0};
    if (ioctl(fd, EVIOCGBIT(0, sizeof(bits)), bits) < 0) return false;
    return (bits[EV_KEY / (8 * sizeof(unsigned long))] >> (EV_KEY % (8 * sizeof(unsigned long)))) & 1UL;
}

static void *evdev_thread(void *arg) {
    Telemetry *tm = arg;
    struct pollfd pfds[MAX_EVDEV_FDS];
    int nfds = 0;

    DIR *d = opendir("/dev/input");
    if (!d) return NULL;

    struct dirent *ent;
    while ((ent = readdir(d)) != NULL && nfds < MAX_EVDEV_FDS) {
        if (strncmp(ent->d_name, "event", 5) != 0) continue;
        char path[256];
        snprintf(path, sizeof(path), "/dev/input/%s", ent->d_name);
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;

        char name[128] = {0};
        ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name);
        /* Skip xremap virtual keyboard to prevent double-counting remapped keys. */
        if (strcmp(name, "xremap") == 0 || !has_ev_key(fd)) {
            close(fd);
            continue;
        }
        pfds[nfds].fd = fd;
        pfds[nfds].events = POLLIN;
        nfds++;
    }
    closedir(d);

    while (!g_stop && nfds > 0) {
        int rc = poll(pfds, (nfds_t)nfds, 100);
        if (rc <= 0) continue;

        for (int i = 0; i < nfds; i++) {
            if (!(pfds[i].revents & POLLIN)) continue;
            struct input_event ev;
            while (read(pfds[i].fd, &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
                if (ev.type != EV_KEY || ev.value != 1) continue;

                double t = now_mono() - tm->t0;
                int has = atomic_load(&tm->has_cursor);
                int cx = atomic_load(&tm->cursor_x);
                int cy = atomic_load(&tm->cursor_y);

                if (ev.code == BTN_LEFT || ev.code == BTN_RIGHT || ev.code == BTN_MIDDLE) {
                    if (has) {
                        log_line(tm, "{\"t\":%.3f,\"e\":\"click\",\"btn\":%u,\"x\":%d,\"y\":%d}\n",
                                 t, ev.code, cx, cy);
                    } else {
                        log_line(tm, "{\"t\":%.3f,\"e\":\"click\",\"btn\":%u}\n", t, ev.code);
                    }
                } else if (ev.code >= 1 && ev.code <= 248 && !is_modifier_key(ev.code)) {
                    if (has) {
                        log_line(tm, "{\"t\":%.3f,\"e\":\"key\",\"code\":%u,\"x\":%d,\"y\":%d}\n",
                                 t, ev.code, cx, cy);
                    } else {
                        log_line(tm, "{\"t\":%.3f,\"e\":\"key\",\"code\":%u}\n", t, ev.code);
                    }
                }
            }
        }
    }

    for (int i = 0; i < nfds; i++) {
        close(pfds[i].fd);
    }
    return NULL;
}

/* ── D-Bus Mutter ScreenCast session bootstrap ─────────────────────────── */

static uint32_t g_node_id = 0;
static GMainLoop *g_dbus_loop = NULL;

static void on_stream_added(GDBusConnection *conn, const gchar *sender, const gchar *path,
                            const gchar *iface, const gchar *signal, GVariant *params, gpointer ud) {
    (void)conn; (void)sender; (void)path; (void)iface; (void)signal; (void)ud;
    g_variant_get(params, "(u)", &g_node_id);
    if (g_dbus_loop) g_main_loop_quit(g_dbus_loop);
}

static gboolean on_dbus_timeout(gpointer ud) {
    (void)ud;
    if (g_dbus_loop) g_main_loop_quit(g_dbus_loop);
    return G_SOURCE_REMOVE;
}

int main(int argc, char **argv) {
    const char *output_name = NULL;
    const char *out_path = NULL;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--output") == 0 && i + 1 < argc) {
            output_name = argv[++i];
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            out_path = argv[++i];
        }
    }

    if (!output_name || !out_path) {
        fprintf(stderr, "Usage: screen-record-telemetry --output <CONNECTOR> --out <FILE>\n");
        return 2;
    }

    struct sigaction sa = {0};
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    Telemetry tm = {0};
    pthread_mutex_init(&tm.out_mu, NULL);
    tm.t0 = now_mono();
    tm.last_logged_x = -999999;
    tm.last_logged_y = -999999;

    tm.out = fopen(out_path, "w");
    if (!tm.out) {
        perror("fopen");
        return 1;
    }
    log_line(&tm, "{\"t\":0.000,\"e\":\"meta\",\"output\":\"%s\"}\n", output_name);

    pthread_t ev_tid;
    bool ev_started = (pthread_create(&ev_tid, NULL, evdev_thread, &tm) == 0);

    pw_init(NULL, NULL);
    GError *err = NULL;
    GDBusConnection *bus = g_bus_get_sync(G_BUS_TYPE_SESSION, NULL, &err);
    char *sess = NULL;
    char *spath = NULL;

    if (bus) {
        GVariantBuilder empty;
        g_variant_builder_init(&empty, G_VARIANT_TYPE("a{sv}"));
        GVariant *res = g_dbus_connection_call_sync(
            bus, "org.gnome.Mutter.ScreenCast", "/org/gnome/Mutter/ScreenCast",
            "org.gnome.Mutter.ScreenCast", "CreateSession",
            g_variant_new("(a{sv})", &empty), G_VARIANT_TYPE("(o)"),
            G_DBUS_CALL_FLAGS_NONE, 3000, NULL, &err);
        if (res) {
            const char *p = NULL;
            g_variant_get(res, "(&o)", &p);
            sess = g_strdup(p);
            g_variant_unref(res);
        } else if (err) {
            g_clear_error(&err);
        }
    }

    if (bus && sess) {
        GVariantBuilder props;
        g_variant_builder_init(&props, G_VARIANT_TYPE("a{sv}"));
        /* cursor-mode 2 = Metadata (SPA_META_Cursor attached per frame). */
        g_variant_builder_add(&props, "{sv}", "cursor-mode", g_variant_new_uint32(2));
        GVariant *res = g_dbus_connection_call_sync(
            bus, "org.gnome.Mutter.ScreenCast", sess,
            "org.gnome.Mutter.ScreenCast.Session", "RecordMonitor",
            g_variant_new("(sa{sv})", output_name, &props), G_VARIANT_TYPE("(o)"),
            G_DBUS_CALL_FLAGS_NONE, 3000, NULL, &err);
        if (res) {
            const char *p = NULL;
            g_variant_get(res, "(&o)", &p);
            spath = g_strdup(p);
            g_variant_unref(res);
        } else if (err) {
            g_clear_error(&err);
        }
    }

    if (bus && sess && spath) {
        g_dbus_loop = g_main_loop_new(NULL, FALSE);
        guint sub = g_dbus_connection_signal_subscribe(
            bus, "org.gnome.Mutter.ScreenCast", "org.gnome.Mutter.ScreenCast.Stream",
            "PipeWireStreamAdded", spath, NULL, G_DBUS_SIGNAL_FLAGS_NONE,
            on_stream_added, NULL, NULL);
        GVariant *res = g_dbus_connection_call_sync(
            bus, "org.gnome.Mutter.ScreenCast", sess,
            "org.gnome.Mutter.ScreenCast.Session", "Start",
            NULL, NULL, G_DBUS_CALL_FLAGS_NONE, 3000, NULL, &err);
        if (res) {
            g_variant_unref(res);
            g_timeout_add(3000, on_dbus_timeout, NULL);
            g_main_loop_run(g_dbus_loop);
        } else if (err) {
            g_clear_error(&err);
        }
        g_dbus_connection_signal_unsubscribe(bus, sub);
        g_main_loop_unref(g_dbus_loop);
        g_dbus_loop = NULL;
    }

    if (g_node_id != 0) {
        tm.pw_loop = pw_thread_loop_new("sr-telemetry", NULL);
        if (tm.pw_loop && pw_thread_loop_start(tm.pw_loop) == 0) {
            pw_thread_loop_lock(tm.pw_loop);
            tm.stream = pw_stream_new_simple(
                pw_thread_loop_get_loop(tm.pw_loop),
                "screen-record-telemetry",
                pw_properties_new(
                    PW_KEY_MEDIA_TYPE, "Video",
                    PW_KEY_MEDIA_CATEGORY, "Capture",
                    PW_KEY_MEDIA_ROLE, "Screen",
                    NULL),
                &stream_events, &tm);

            uint8_t buf[2048];
            struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buf, sizeof(buf));
            const struct spa_pod *params[1];
            struct spa_rectangle def_size = SPA_RECTANGLE(3840, 2160);
            struct spa_rectangle min_size = SPA_RECTANGLE(1, 1);
            struct spa_rectangle max_size = SPA_RECTANGLE(8192, 8192);
            struct spa_fraction zero_fps = SPA_FRACTION(0, 1);
            struct spa_fraction min_fps = SPA_FRACTION(1, 1);
            struct spa_fraction max_fps = SPA_FRACTION(60, 1);
            struct spa_pod_frame f;

            spa_pod_builder_push_object(&b, &f, SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat);
            spa_pod_builder_add(
                &b,
                SPA_FORMAT_mediaType, SPA_POD_Id(SPA_MEDIA_TYPE_video),
                SPA_FORMAT_mediaSubtype, SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
                SPA_FORMAT_VIDEO_format, SPA_POD_CHOICE_ENUM_Id(
                    5, SPA_VIDEO_FORMAT_BGRx, SPA_VIDEO_FORMAT_BGRx, SPA_VIDEO_FORMAT_BGRA,
                    SPA_VIDEO_FORMAT_RGBx, SPA_VIDEO_FORMAT_RGBA),
                SPA_FORMAT_VIDEO_size, SPA_POD_CHOICE_RANGE_Rectangle(&def_size, &min_size, &max_size),
                SPA_FORMAT_VIDEO_framerate, SPA_POD_Fraction(&zero_fps),
                SPA_FORMAT_VIDEO_maxFramerate, SPA_POD_CHOICE_RANGE_Fraction(&max_fps, &min_fps, &max_fps),
                0);
            spa_pod_builder_prop(&b, SPA_FORMAT_VIDEO_modifier, SPA_POD_PROP_FLAG_MANDATORY);
            spa_pod_builder_long(&b, (int64_t)DRM_FORMAT_MOD_INVALID);
            params[0] = spa_pod_builder_pop(&b, &f);

            pw_stream_connect(tm.stream, PW_DIRECTION_INPUT, g_node_id,
                              PW_STREAM_FLAG_AUTOCONNECT, params, 1);
            pw_thread_loop_unlock(tm.pw_loop);
        }
    }

    while (!g_stop) {
        usleep(50000);
    }

    if (tm.pw_loop) {
        pw_thread_loop_lock(tm.pw_loop);
        if (tm.stream) pw_stream_destroy(tm.stream);
        pw_thread_loop_unlock(tm.pw_loop);
        pw_thread_loop_destroy(tm.pw_loop);
    }

    if (bus && sess) {
        GVariant *res = g_dbus_connection_call_sync(
            bus, "org.gnome.Mutter.ScreenCast", sess,
            "org.gnome.Mutter.ScreenCast.Session", "Stop",
            NULL, NULL, G_DBUS_CALL_FLAGS_NONE, 2000, NULL, NULL);
        if (res) g_variant_unref(res);
    }

    if (ev_started) {
        pthread_join(ev_tid, NULL);
    }

    pthread_mutex_lock(&tm.out_mu);
    if (tm.out) {
        fclose(tm.out);
        tm.out = NULL;
    }
    pthread_mutex_unlock(&tm.out_mu);
    pthread_mutex_destroy(&tm.out_mu);

    g_free(sess);
    g_free(spath);
    if (bus) g_object_unref(bus);
    pw_deinit();
    return 0;
}

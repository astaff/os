/*
 * test_camera_overlay.c — Build-time & install-check verification suite for
 *                         camera-overlay (SVG sprites, 1-Euro head tracker,
 *                         XRGB8888 blitting, and end-to-end NEON YOLO26n-pose).
 *
 * Usage:
 *   test_camera_overlay <asset_dir> [--with-model]
 */

#define _GNU_SOURCE
#include <assert.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "ane_pose_engine.h"
#include "svg_overlay.h"

static void test_head_tracker(void) {
    HeadTracker tr;
    head_tracker_init(&tr, 0.7f, 0.012f, 1.0f, 3);

    HeadDetection in = { .cx = 320.0f, .cy = 180.0f, .head_w = 120.0f, .roll_rad = 0.1f, .score = 0.9f };
    HeadDetection out[4];

    int n = head_tracker_update(&tr, &in, 1, 1.00, out, 4);
    assert(n == 1);
    assert(fabsf(out[0].cx - 320.0f) < 1.0f);
    assert(fabsf(out[0].head_w - 120.0f) < 1.0f);

    /* Hold through brief occlusion (<= 3 missed frames) then drop. */
    assert(head_tracker_update(&tr, NULL, 0, 1.03, out, 4) == 1);
    assert(head_tracker_update(&tr, NULL, 0, 1.06, out, 4) == 1);
    assert(head_tracker_update(&tr, NULL, 0, 1.09, out, 4) == 1);
    assert(head_tracker_update(&tr, NULL, 0, 1.12, out, 4) == 0);
    printf("PASS: head_tracker 1-Euro smoothing & occlusion timeout\n");
}

static void test_svg_sprites_and_blitting(const char *asset_dir) {
    struct {
        const char *file;
        int w, h;
        float ax, ay;
        SvgSprite spr;
    } specs[5] = {
        { "reindeer_horns.svg",  512, 332, 0.5f, 218.0f / 260.0f, {0} },
        { "santa_hat.svg",       512, 332, 0.5f, 202.0f / 260.0f, {0} },
        { "dizzy_star.svg",      200, 200, 0.5f, 0.5f,            {0} },
        { "pelican_bicycle.svg", 400, 300, 0.5f, 240.0f / 300.0f, {0} },
        { "pelican_wheel.svg",   130, 130, 0.5f, 0.5f,            {0} },
    };

    for (int i = 0; i < 5; i++) {
        char path[512];
        snprintf(path, sizeof(path), "%s/%s", asset_dir, specs[i].file);
        int rc = svg_sprite_load(&specs[i].spr, path, specs[i].w, specs[i].h, specs[i].ax, specs[i].ay);
        if (rc != 0) {
            fprintf(stderr, "FAIL: svg_sprite_load('%s') returned %d\n", path, rc);
            exit(1);
        }
        assert(specs[i].spr.nonzero_alpha_pixels > 100);
        printf("PASS: rasterized %-20s (%dx%d, %zu opaque/alpha px)\n",
               specs[i].file, specs[i].spr.width, specs[i].spr.height,
               specs[i].spr.nonzero_alpha_pixels);
    }

    /* Composite all 4 active overlay modes onto a 640x360 framebuffer and verify pixels changed. */
    const int fw = 640, fh = 360;
    uint32_t *fb = (uint32_t *)calloc((size_t)fw * (size_t)fh, sizeof(uint32_t));
    assert(fb != NULL);

    svg_blit_for_head(fb, fw, fh, &specs[0].spr, 320.0f, 180.0f, 110.0f, 0.05f, 2.25f);
    svg_blit_for_head(fb, fw, fh, &specs[1].spr, 320.0f, 180.0f, 110.0f, -0.05f, 1.85f);
    svg_blit_dizzy_stars(fb, fw, fh, &specs[2].spr, 320.0f, 180.0f, 110.0f, 0.75f, 1.55f);
    svg_blit_pelican_orbit(fb, fw, fh, &specs[3].spr, &specs[4].spr, 320.0f, 180.0f, 110.0f, 0.75f);

    size_t drawn = 0;
    for (int i = 0; i < fw * fh; i++) {
        if (fb[i] != 0) drawn++;
    }
    assert(drawn > 1000);
    printf("PASS: XRGB8888 overlay compositing (%zu pixels rendered)\n", drawn);

    free(fb);
    for (int i = 0; i < 5; i++) svg_sprite_free(&specs[i].spr);
}

static void test_neon_pose_model(const char *asset_dir) {
    char bundle[512], weights[512];
    snprintf(bundle, sizeof(bundle), "%s/yolo26n_pose_320.aneb", asset_dir);
    snprintf(weights, sizeof(weights), "%s/yolo26n_pose_weights.fp16", asset_dir);
    if (access(bundle, R_OK) != 0 || access(weights, R_OK) != 0) {
        fprintf(stderr, "FAIL: missing compiled pose assets in %s\n", asset_dir);
        exit(1);
    }

    AnePoseConfig cfg;
    ane_pose_default_config(&cfg);
    cfg.mode = ANE_MODE_NEON;
    cfg.num_threads = 2;
    cfg.weights_path = weights;

    AnePoseEngine *eng = ane_pose_init_ex(bundle, &cfg);
    if (!eng) {
        fprintf(stderr, "FAIL: ane_pose_init_ex failed in NEON mode\n");
        exit(1);
    }

    uint32_t h = 0, w = 0, row = 0;
    uint16_t *in = ane_pose_get_input_buf(eng, &h, &w, &row);
    uint32_t sz = ane_pose_img_size(eng);
    assert(in != NULL && sz == 320 && h == sz && w == sz && row == sz);
    assert(ane_pose_num_ane_ops(eng) == 0);
    assert(ane_pose_num_neon_ops(eng) == 111);

    memset(in, 0, (size_t)3 * sz * sz * sizeof(uint16_t));
    AneHeadPose poses[16];
    AneInferTiming timing;
    memset(&timing, 0, sizeof(timing));
    int n = ane_pose_infer(eng, in, 0.35f, poses, 16, &timing);
    assert(n >= 0);
    printf("PASS: NEON YOLO26n-pose 111-op forward pass (%.2f ms, %d dets, 0 ANE ops)\n",
           timing.total_us / 1000.0, n);
    ane_pose_destroy(eng);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s <asset_dir> [--with-model]\n", argv[0]);
        return 2;
    }
    const char *asset_dir = argv[1];
    int with_model = (argc >= 3 && strcmp(argv[2], "--with-model") == 0);

    test_head_tracker();
    test_svg_sprites_and_blitting(asset_dir);
    if (with_model) {
        test_neon_pose_model(asset_dir);
    }
    return 0;
}

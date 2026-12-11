#ifndef REINDEER_BUNDLE_FORMAT_H
#define REINDEER_BUNDLE_FORMAT_H

#include <stdint.h>

/*
 * Compact AOT binary bundle format for YOLO26n-pose compiled to H16G HWX.
 * Magic: "ANEB" (0x42454E41), Version: 1.
 *
 * File layout:
 *   AneBundleHeader
 *   AneOpEntry[num_ops]          (fixed table of all active Conv/DWConv H16 HWX ops)
 *   raw payload blobs (8-byte aligned): hwx bytes + 4 ABI-3 sections per op
 */

#define ANEB_MAGIC   0x42454E41u /* "ANEB" */
#define ANEB_VERSION 1u

enum {
    ANEB_OP_CONV1X1       = 0,
    ANEB_OP_CONV3X3_S1    = 1,
    ANEB_OP_CONV3X3_S2    = 2, /* lowered to im2col(3x3, s=2) -> H16 Conv1x1 */
    ANEB_OP_DWCONV3X3_S1  = 3,
};

typedef struct {
    uint32_t magic;
    uint32_t version;
    uint32_t img_size;       /* e.g. 320 or 640 */
    uint32_t num_ops;        /* 111 for YOLO26n-pose */
    uint32_t num_classes;    /* 1 for pose */
    uint32_t num_kpts;       /* 17 for COCO pose */
    uint32_t strides[3];     /* {8, 16, 32} */
    uint32_t reserved;
} AneBundleHeader;

typedef struct {
    char     name[48];       /* e.g. "model.0", "model.23.o2o_cv4.0.0" */
    uint32_t op_kind;        /* ANEB_OP_* */
    uint32_t cin_logical;    /* logical input channels (before im2col x9 for stride-2) */
    uint32_t cout_logical;   /* logical output channels */
    uint32_t cout_padded;    /* padded output channels (multiple of 16) */
    uint32_t in_h;           /* logical input H (before stride-2) */
    uint32_t in_w;           /* logical input W (before stride-2) */
    uint32_t out_h;          /* output H */
    uint32_t out_w;          /* output W */
    uint32_t ane_in_c;       /* ANE HWX input channels (cin*9 for stride-2) */
    uint32_t ane_in_row_el;  /* ANE physical input row stride in fp16 elements (mult of 32) */
    uint32_t ane_out_row_el; /* ANE physical output row stride in fp16 elements (mult of 32) */
    uint32_t reserved;
    uint64_t hwx_off;        /* file offset of HWX Mach-O bytes */
    uint32_t hwx_size;
    uint32_t sec_sizes[4];   /* GENERIC, OPERATION, PROCEDURE, TEXT_PROPERTIES */
    uint64_t sec_offs[4];    /* file offsets of the 4 auxiliary sections */
} AneOpEntry;

#endif /* REINDEER_BUNDLE_FORMAT_H */

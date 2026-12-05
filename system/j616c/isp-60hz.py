#!/usr/bin/env python3
"""Set V4L2_CID_POWER_LINE_FREQUENCY = 2 (60 Hz) on an Apple ISP video node at udev probe."""
import fcntl
import os
import struct
import sys

VIDIOC_S_CTRL = 0xc008561c
V4L2_CID_POWER_LINE_FREQUENCY = 0x00980918


def main():
    if len(sys.argv) < 2:
        return 0
    try:
        fd = os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return 0
    try:
        buf = bytearray(struct.pack('<Ii', V4L2_CID_POWER_LINE_FREQUENCY, 2))
        fcntl.ioctl(fd, VIDIOC_S_CTRL, buf, True)
    except OSError:
        pass
    finally:
        os.close(fd)
    return 0


if __name__ == '__main__':
    sys.exit(main())

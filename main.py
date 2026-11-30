#!/usr/bin/env python3
import glob
import mmap
import os
import select
import struct
import sys
import termios
import time
import tty

# Linux input_event struct on 32-bit x86 (i386/i686):
# struct timeval (2 x uint32 = 8 bytes) + type (uint16) + code (uint16) + value (int32)
EVENT_FMT = "<IIHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)
EV_KEY = 0x01
KEY_Q = 16
KEY_A = 30
KEY_D = 32
KEY_LEFT = 105
KEY_RIGHT = 106


def get_fb_info():
    with open("/sys/class/graphics/fb0/virtual_size") as f:
        w, h = map(int, f.read().strip().split(","))
    with open("/sys/class/graphics/fb0/bits_per_pixel") as f:
        bpp = int(f.read().strip())
    with open("/sys/class/graphics/fb0/stride") as f:
        stride = int(f.read().strip())
    return w, h, bpp, stride


def pack_color(rgb, bpp):
    r, g, b = rgb
    if bpp == 32:
        return struct.pack("BBBB", b, g, r, 255)
    if bpp == 16:
        return struct.pack("<H", ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3))
    raise RuntimeError(f"Unsupported bpp: {bpp}")


def open_evdev_devices():
    fds = []
    for path in sorted(glob.glob("/dev/input/event*")):
        try:
            fds.append(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass
    return fds


def main():
    w, h, bpp, stride = get_fb_info()
    bpx = bpp // 8
    fb = open("/dev/fb0", "r+b", buffering=0)
    mm = mmap.mmap(fb.fileno(), h * stride)
    buf = bytearray(h * stride)

    bg = pack_color((18, 20, 28), bpp)
    paddle_px = pack_color((90, 200, 250), bpp)
    ball_px = pack_color((255, 255, 255), bpp)
    brick_colors = [
        pack_color((240, 80, 80), bpp),
        pack_color((245, 165, 65), bpp),
        pack_color((240, 220, 75), bpp),
        pack_color((85, 215, 120), bpp),
    ]

    def fill_rect(x, y, rw, rh, px):
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(w, int(x + rw)), min(h, int(y + rh))
        if x1 <= x0 or y1 <= y0:
            return
        row = px * (x1 - x0)
        for py in range(y0, y1):
            off = py * stride + x0 * bpx
            buf[off : off + len(row)] = row

    pw, ph = w // 6, 12
    px_pos = (w - pw) // 2
    py_pos = h - 30
    bx, by = w // 2, h // 2
    vx, vy = 4, -4
    bs = 10

    cols, rows = 8, 4
    gap = 6
    bw = (w - gap * (cols + 1)) // cols
    bh = 18
    bricks = [
        [gap + c * (bw + gap), 30 + r * (bh + gap), brick_colors[r]]
        for r in range(rows)
        for c in range(cols)
    ]

    ev_fds = open_evdev_devices()
    held_keys = set()

    # Also keep non-blocking terminal input active as a fallback (ttyS0)
    tty_fd = sys.stdin.fileno()
    has_tty = os.isatty(tty_fd)
    old_tty = termios.tcgetattr(tty_fd) if has_tty else None
    if has_tty:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()

    won = False

    try:
        if has_tty:
            tty.setcbreak(tty_fd)

        while True:
            t0 = time.monotonic()

            # 1. Read raw PS/2 / evdev events (/dev/input/event*) from VGA display focus
            for efd in ev_fds:
                while True:
                    try:
                        data = os.read(efd, EVENT_SIZE)
                    except BlockingIOError:
                        break
                    if len(data) < EVENT_SIZE:
                        break
                    _, _, ev_type, code, value = struct.unpack(EVENT_FMT, data)
                    if ev_type == EV_KEY:
                        if value in (1, 2):  # key press / auto-repeat
                            held_keys.add(code)
                        elif value == 0:     # key release
                            held_keys.discard(code)

            if KEY_Q in held_keys:
                return
            if KEY_A in held_keys or KEY_LEFT in held_keys:
                px_pos = max(0, px_pos - 9)
            if KEY_D in held_keys or KEY_RIGHT in held_keys:
                px_pos = min(w - pw, px_pos + 9)

            # 2. Drain any terminal keystrokes (ttyS0)
            if has_tty:
                while select.select([tty_fd], [], [], 0)[0]:
                    ch = os.read(tty_fd, 3)
                    if ch in (b"q", b"Q", b"\x03"):
                        return
                    elif ch in (b"a", b"A", b"\x1b[D"):
                        px_pos = max(0, px_pos - 28)
                    elif ch in (b"d", b"D", b"\x1b[C"):
                        px_pos = min(w - pw, px_pos + 28)

            bx += vx
            by += vy

            # Wall & ceiling bounce
            if bx <= 0 or bx + bs >= w:
                vx = -vx
                bx = max(0, min(w - bs, bx))
            if by <= 0:
                vy = -vy
                by = 0

            # Paddle bounce
            if (
                vy > 0
                and py_pos <= by + bs <= py_pos + ph
                and px_pos - bs <= bx <= px_pos + pw
            ):
                vy = -abs(vy)
                hit_offset = ((bx + bs / 2) - (px_pos + pw / 2)) / (pw / 2)
                vx = max(-6, min(6, int(round(hit_offset * 5)) or vx))

            # Brick collision
            for i, (rx, ry, _) in enumerate(bricks):
                if rx - bs <= bx <= rx + bw and ry - bs <= by <= ry + bh:
                    bricks.pop(i)
                    vy = -vy
                    break

            if not bricks:
                won = True
                break
            if by > h:
                break

            # Render frame to RAM buffer, then blit to /dev/fb0
            fill_rect(0, 0, w, h, bg)
            for rx, ry, color in bricks:
                fill_rect(rx, ry, bw, bh, color)
            fill_rect(px_pos, py_pos, pw, ph, paddle_px)
            fill_rect(bx, by, bs, bs, ball_px)

            mm.seek(0)
            mm.write(buf)

            dt = time.monotonic() - t0
            if dt < 0.02:  # ~50 FPS
                time.sleep(0.02 - dt)
    finally:
        for efd in ev_fds:
            os.close(efd)
        if has_tty and old_tty is not None:
            termios.tcsetattr(tty_fd, termios.TCSADRAIN, old_tty)
            sys.stdout.write("\033[?25h\n")
            sys.stdout.flush()
        mm.close()
        fb.close()
        score = (cols * rows - len(bricks)) * 10
        print(f"{'You Win!' if won else 'Game Over!'} Score: {score}")


if __name__ == "__main__":
    main()

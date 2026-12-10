"""Set a usable clock in RAM before validating TLS on a cold boot."""

import secrets
import socket
import struct
import time

from ground_control.release import require

NTP_OFFSET = 2208988800
TIME_SERVERS = ("162.159.200.1", "216.239.35.0", "129.6.15.28")
FIVE_YEARS = 5 * 366 * 86400


def sample(server, build_epoch):
    request = bytearray(48)
    request[0] = 0x23  # Version 4, client mode.
    request[40:48] = secrets.token_bytes(8)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(2)
        connection.connect((server, 123))
        connection.send(request)
        response = connection.recv(512)
    require(len(response) >= 48 and response[0] >> 6 != 3 and response[0] & 7 == 4
            and 1 <= response[1] <= 15 and response[24:32] == request[40:48], "Invalid network time reply")
    timestamp, = struct.unpack_from("!I", response, 40)
    epoch = timestamp - NTP_OFFSET
    if epoch < build_epoch - FIVE_YEARS:
        epoch += 2**32  # NTP era rollover in 2036.
    require(build_epoch <= epoch <= build_epoch + FIVE_YEARS, "Network clock outside the recovery window")
    return epoch


def set_clock(build_epoch):
    times = []
    for server in TIME_SERVERS:
        try:
            times.append(sample(server, build_epoch))
        except (ValueError, OSError):
            continue
    times.sort()
    for first, second in zip(times, times[1:]):
        if second - first <= 300:
            time.clock_settime(time.CLOCK_REALTIME, first)
            return
    require(time.time() >= build_epoch, "Recovery could not determine the date. Use a network with time service.")

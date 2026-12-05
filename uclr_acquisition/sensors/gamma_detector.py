"""Gamma detector (Teensy with six photodiodes): one measurement per request, no estimation.

The port stays open while the device is enabled. A measurement sends "START <duration_ms>",
waits, and reads the serial buffer once at the end: the Teensy reports every 500 ms
"<time_ms>,<CH1..CH6>,<DELTA1..DELTA6>" (CH = cumulative counts since START) and ends with
"FINISHED", so the last report holds the counts of the whole measurement.

One file per measurement: gamma_detector/<recording>/<timestamp>.csv with one row
    timestamp (PC time right after the result was received = clock of the other devices),
    window_s, ch1..ch6
"""

import csv
import os
import threading
import time

import serial

CHANNELS = 6
FINISH_TIMEOUT_S = 2.0  # how long past the duration to wait for FINISHED


class GammaDetector:
    def __init__(self, port, baudrate=115200):
        self.port = port
        self.baudrate = baudrate
        self.output_dir = "gamma_detector"
        self.ser = None
        self.is_connected = False
        self.busy = threading.Lock()

    @property
    def is_measuring(self):
        return self.busy.locked()

    def connect(self):
        try:
            self.ser = serial.Serial(self.port, baudrate=self.baudrate, timeout=0)
            time.sleep(0.1)
            self.ser.reset_input_buffer()
            self.is_connected = True
            print("Gamma detector connected.")
        except Exception as e:
            print(f"Gamma detector connection failed: {e}")
            raise Exception(f"Gamma detector connection failed: {e}")

    def disconnect(self):
        with self.busy:  # never close the port in the middle of a measurement
            if self.ser and self.ser.is_open:
                self.ser.close()
            self.is_connected = False
        print("Gamma detector disconnected.")

    def measure(self, recording_id, duration_s):
        """Blocking measurement (green sleep under eventlet: the server keeps running)."""
        if not self.is_connected:
            raise RuntimeError("Gamma detector is not connected.")
        if not self.busy.acquire(blocking=False):
            raise RuntimeError("A detector measurement is already running.")
        try:
            return self._measure(recording_id, duration_s)
        finally:
            self.busy.release()

    def _measure(self, recording_id, duration_s):
        self.ser.reset_input_buffer()
        self.ser.write(f"START {int(round(duration_s * 1000))}\n".encode())
        time.sleep(duration_s)

        received = b""
        deadline = time.time() + FINISH_TIMEOUT_S
        while b"FINISHED" not in received.upper() and time.time() < deadline:
            time.sleep(0.05)
            received += self.ser.read(self.ser.in_waiting or 1)
        timestamp = time.time()
        finished = b"FINISHED" in received.upper()
        if not finished:
            self.ser.write(b"STOP\n")  # do not leave the Teensy counting

        last_report = None
        for line in received.decode(errors="ignore").splitlines():
            try:
                values = [float(value) for value in line.strip().split(",")]
            except ValueError:
                continue  # status lines
            if len(values) == 1 + 2 * CHANNELS:
                last_report = values
        if last_report is None:
            raise RuntimeError("No data received from the gamma detector.")

        window_s = last_report[0] / 1000.0
        counts = [int(value) for value in last_report[1:1 + CHANNELS]]
        self._save(recording_id, timestamp, window_s, counts)
        print(f"Gamma detector: {window_s:g} s, counts {counts}" + ("" if finished else " (no FINISHED, stopped)"))
        return {
            "status": "ok" if finished else "incomplete",
            "timestamp": timestamp,
            "window_s": window_s,
            "counts": counts,
        }

    def _save(self, recording_id, timestamp, window_s, counts):
        directory = os.path.join(self.output_dir, recording_id)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{timestamp:.6f}.csv"), "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "window_s", *(f"ch{i}" for i in range(1, CHANNELS + 1))])
            writer.writerow([f"{timestamp:.6f}", f"{window_s:g}", *counts])

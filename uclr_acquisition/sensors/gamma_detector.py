"""Gamma detector (Teensy with six photodiodes): continuous counting cut into windows, no estimation.

The port stays open while the device is enabled. The Teensy reports every 500 ms
"<time_ms>,<CH1..CH6>,<DELTA1..DELTA6>" (CH = cumulative counts since START, DELTA = counts
since the previous report) and ends a START with "FINISHED".

During a recording, start() counts without a break until stop(), as gamma_test.py
(messquellen.TeensyReader): one long START, sent again when it ends. The reports are cut into
consecutive windows of window_s; every full window is one measurement. The unfinished last
window is dropped.

One file per measurement: gamma_detector/<recording>/<timestamp>.csv with one row
    timestamp (PC time when the report closing the window was received = end of the window,
    clock of the other devices), window_s, ch1..ch6
"""

import csv
import os
import threading
import time

import serial

CHANNELS = 6
SESSION_MS = 3_600_000   # length of one START; sent again when it ends
NO_DATA_TIMEOUT_S = 5.0  # measuring stops with an error when no report comes for this long


class GammaDetector:
    def __init__(self, port, baudrate=115200):
        self.port = port
        self.baudrate = baudrate
        self.output_dir = "gamma_detector"
        self.ser = None
        self.is_connected = False
        self.window_s = None
        self.measurements = 0
        self.last = None
        self.error = None
        self._recording_id = None
        self._on_measurement = None
        self._on_error = None
        self._thread = None
        self._stop = threading.Event()

    @property
    def is_measuring(self):
        return self._thread is not None and self._thread.is_alive()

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
        self.stop()  # never close the port in the middle of a measurement
        if self.ser and self.ser.is_open:
            self.ser.close()
        self.is_connected = False
        print("Gamma detector disconnected.")

    def start(self, recording_id, window_s, on_measurement=None, on_error=None):
        """Count without a break; every window_s one measurement of the recording.
        In the measuring thread: on_measurement(result) for each saved one, on_error(message)
        when measuring stops on an error."""
        if not self.is_connected:
            raise RuntimeError("Gamma detector is not connected.")
        if self.is_measuring:
            raise RuntimeError("The gamma detector is already measuring.")
        self._recording_id, self.window_s = recording_id, float(window_s)
        self._on_measurement, self._on_error = on_measurement, on_error
        self.measurements, self.last, self.error = 0, None, None
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="gamma-detector", daemon=True)
        self._thread.start()
        print(f"Gamma detector: measuring, one measurement every {window_s:g} s")

    def stop(self):
        """Stop counting (the full windows are saved). Returns the number of measurements,
        None when it was not started."""
        if self._thread is None:
            return None
        self._stop.set()
        self._thread.join()
        self._thread = None
        print(f"Gamma detector: stopped, {self.measurements} measurements")
        return self.measurements

    def _run(self):
        try:
            for timestamp, counts, window_s in self._windows(self.window_s):
                self._save(self._recording_id, timestamp, window_s, counts)
                self.measurements += 1
                self.last = {"timestamp": timestamp, "window_s": window_s, "counts": counts}
                print(f"Gamma detector: {window_s:g} s, counts {counts}")
                if self._on_measurement is not None:
                    try:
                        self._on_measurement(self.last)
                    except Exception as exc:
                        print(f"Gamma detector: on_measurement failed: {exc}")
        except Exception as exc:
            self.error = str(exc)
            print(f"Gamma detector: measuring stopped: {exc}")
            if self._on_error is not None:
                self._on_error(self.error)

    def _windows(self, window_s):
        """Consecutive windows until stopped: (end timestamp, counts [6], window [s]). A window
        ends at the report closest to window_s after its start (whole reports of the Teensy)."""
        window_ms = window_s * 1000.0
        counts, elapsed_ms = [0] * CHANNELS, 0.0
        for timestamp, delta, dt_ms in self._reports():
            counts = [count + value for count, value in zip(counts, delta)]
            elapsed_ms += dt_ms
            if elapsed_ms + dt_ms / 2 >= window_ms:
                yield timestamp, counts, elapsed_ms / 1000.0
                counts, elapsed_ms = [0] * CHANNELS, 0.0

    def _start_command(self):
        self.ser.write(f"START {SESSION_MS}\n".encode())

    def _reports(self):
        """Teensy reports until stopped: (PC time of receipt, DELTA [6], ms since the previous report)."""
        self.ser.reset_input_buffer()
        self._start_command()
        buffer, previous_ms, last_report_time = b"", None, time.time()
        try:
            while not self._stop.is_set():
                chunk = self.ser.read(self.ser.in_waiting or 1)
                now = time.time()
                if not chunk:
                    if now - last_report_time > NO_DATA_TIMEOUT_S:
                        raise RuntimeError(f"No data from the gamma detector for {NO_DATA_TIMEOUT_S:g} s.")
                    time.sleep(0.01)
                    continue
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for raw in lines:
                    line = raw.decode(errors="ignore").strip()
                    if line.upper().startswith(("FINISHED", "STOPPED")):
                        previous_ms = None  # the START ended: count on, its time starts again
                        self._start_command()
                        continue
                    try:
                        values = [float(value) for value in line.split(",")]
                    except ValueError:
                        continue  # status lines
                    if len(values) != 1 + 2 * CHANNELS:
                        continue
                    last_report_time = now
                    time_ms = values[0]
                    dt_ms = time_ms if previous_ms is None or time_ms <= previous_ms else time_ms - previous_ms
                    previous_ms = time_ms
                    yield now, [int(round(value)) for value in values[1 + CHANNELS:]], dt_ms
        finally:
            try:
                self.ser.write(b"STOP\n")  # do not leave the Teensy counting
            except Exception:
                pass

    def _save(self, recording_id, timestamp, window_s, counts):
        directory = os.path.join(self.output_dir, recording_id)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{timestamp:.6f}.csv"), "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "window_s", *(f"ch{i}" for i in range(1, CHANNELS + 1))])
            writer.writerow([f"{timestamp:.6f}", f"{window_s:g}", *counts])

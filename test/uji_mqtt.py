#!/usr/bin/env python3
"""uji_mqtt.py - verifikasi kontrak MQTT Smart Gas Leak Detector.

Contoh:
    pip install paho-mqtt
    python3 test/uji_mqtt.py --host 192.168.88.248

Skrip ini hanya membaca data. Kecuali --skip-threshold-write, skrip juga
mengubah threshold sementara lalu mengembalikannya ke nilai awal.
"""

import argparse
import json
import os
import queue
import statistics
import time

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("Paket paho-mqtt belum terpasang. Jalankan: pip install paho-mqtt")
    raise SystemExit(2)


class TestFailure(Exception):
    pass


class Collector:
    def __init__(self):
        self.data = []
        self.states = []
        self.availability = []
        self.errors = []
        self.connected = False
        self.connect_error = None
        self.last_state = None
        self.last_availability = None
        self.state_seq = 0


def make_client(client_id):
    try:
        from paho.mqtt.enums import CallbackAPIVersion

        return mqtt.Client(CallbackAPIVersion.VERSION2, client_id=client_id)
    except (ImportError, AttributeError):
        return mqtt.Client(client_id=client_id)


def int_field(obj, key):
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--prefix", default="gas/rumah1")
    parser.add_argument(
        "--count",
        type=int,
        default=6,
        help="jumlah pesan data yang diperiksa (minimal 2)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="batas waktu menunggu pesan (detik)",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.35,
        help="toleransi interval data terhadap 1 detik",
    )
    parser.add_argument(
        "--skip-threshold-write",
        action="store_true",
        help="jangan mengubah threshold; hanya baca dan validasi",
    )
    args = parser.parse_args()

    if args.count < 2:
        print("FAIL: --count minimal 2")
        return 2

    prefix = args.prefix.rstrip("/")
    if not prefix:
        print("FAIL: --prefix tidak boleh kosong")
        return 2

    topics = {
        "data": f"{prefix}/data",
        "state": f"{prefix}/threshold/state",
        "set": f"{prefix}/threshold/set",
        "avail": f"{prefix}/availability",
    }

    collector = Collector()
    messages = queue.Queue()
    client = make_client(f"uji-mqtt-{os.getpid()}")

    def on_connect(client, userdata, flags, reason_code, properties=None):
        rc = int(getattr(reason_code, "value", reason_code))
        if rc != 0:
            collector.connect_error = f"rc={rc}"
            return
        collector.connected = True
        for topic in (topics["data"], topics["state"], topics["avail"]):
            client.subscribe(topic, qos=0)

    def on_message(client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="replace")
        messages.put((time.monotonic(), msg.topic, payload))

    client.on_connect = on_connect
    client.on_message = on_message

    def handle(t, topic, payload):
        if topic == topics["data"]:
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                collector.errors.append(f"data bukan JSON: {payload!r}")
                return
            if not isinstance(obj, dict):
                collector.errors.append(f"data bukan objek JSON: {payload!r}")
                return
            raw = int_field(obj, "raw")
            avg = int_field(obj, "avg")
            status = obj.get("status")
            if raw is None or avg is None or status not in ("WARMUP", "SAFE", "ALARM"):
                collector.errors.append(f"field data tidak valid: {payload!r}")
                return
            if not (0 <= raw <= 4095 and 0 <= avg <= 4095):
                collector.errors.append(f"nilai ADC di luar 0..4095: {payload!r}")
                return
            collector.data.append(
                {"t": t, "raw": raw, "avg": avg, "status": status}
            )
        elif topic == topics["state"]:
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                collector.errors.append(f"threshold/state bukan JSON: {payload!r}")
                return
            if not isinstance(obj, dict):
                collector.errors.append(f"threshold/state bukan objek: {payload!r}")
                return
            on = int_field(obj, "on")
            off = int_field(obj, "off")
            if on is None or off is None:
                collector.errors.append(f"threshold/state tidak valid: {payload!r}")
                return
            collector.last_state = {"t": t, "on": on, "off": off}
            collector.states.append(collector.last_state)
            collector.state_seq += 1
        elif topic == topics["avail"]:
            collector.last_availability = payload
            collector.availability.append((t, payload))

    def pump(predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            try:
                item = messages.get(timeout=0.2)
            except queue.Empty:
                continue
            handle(*item)
        return predicate()

    def drain(seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                item = messages.get(timeout=0.2)
            except queue.Empty:
                continue
            handle(*item)

    def current_state():
        if collector.last_state is None:
            return None
        return (collector.last_state["on"], collector.last_state["off"])

    print(f"Broker {args.host}:{args.port}, prefix {prefix}")

    try:
        client.connect(args.host, args.port, keepalive=30)
    except OSError as exc:
        print(f"FAIL: tidak bisa terhubung ke broker: {exc}")
        return 1

    client.loop_start()
    original = None
    rc = 0

    try:
        if not pump(
            lambda: collector.connected or collector.connect_error is not None,
            args.timeout,
        ):
            raise TestFailure("tidak ada respons connect dari broker")
        if collector.connect_error:
            raise TestFailure(f"connect MQTT gagal: {collector.connect_error}")

        if not pump(lambda: collector.last_availability == "online", args.timeout):
            raise TestFailure(
                "availability 'online' tidak diterima; ESP32 mungkin offline"
            )
        print("OK  availability: online")

        if not pump(lambda: collector.last_state is not None, args.timeout):
            raise TestFailure("threshold/state retained tidak diterima")
        original = current_state()
        on, off = original
        if not (0 <= off < on <= 4095):
            raise TestFailure(f"threshold awal tidak valid: on={on} off={off}")
        print(f"OK  threshold awal: on={on} off={off}")

        if not pump(lambda: len(collector.data) >= args.count, args.timeout):
            detail = f"; error: {collector.errors[0]}" if collector.errors else ""
            raise TestFailure(
                f"hanya menerima {len(collector.data)} dari {args.count} data "
                f"dalam {args.timeout:.0f} detik{detail}"
            )

        if collector.errors:
            raise TestFailure("; ".join(collector.errors[:3]))

        intervals = [
            b["t"] - a["t"] for a, b in zip(collector.data, collector.data[1:])
        ]
        bad = [dt for dt in intervals if abs(dt - 1.0) > args.tolerance]
        if bad:
            raise TestFailure(
                "interval data di luar toleransi: "
                f"min={min(intervals):.3f}s max={max(intervals):.3f}s"
            )

        statuses = sorted({item["status"] for item in collector.data})
        print(
            f"OK  data: {len(collector.data)} pesan, "
            f"interval rata-rata {statistics.mean(intervals):.3f}s, "
            f"status={','.join(statuses)}"
        )

        if args.skip_threshold_write:
            print("SKIP uji tulis threshold (--skip-threshold-write)")
        else:
            cases = [
                ("on == off", {"on": off, "off": off}),
                ("on < off", {"on": off, "off": on}),
                ("on > 4095", {"on": 4096, "off": min(off, 4095)}),
                ("off < 0", {"on": max(on, 1), "off": -1}),
                ("off hilang", {"on": on}),
            ]
            for label, payload_obj in cases:
                before = collector.state_seq
                client.publish(topics["set"], json.dumps(payload_obj), qos=0)
                pump(lambda: collector.state_seq > before, 2.0)
                drain(0.5)
                if current_state() != original:
                    raise TestFailure(
                        f"threshold tidak valid '{label}' diterima: {current_state()}"
                    )
                print(f"OK  {label}: ditolak")

            before = collector.state_seq
            client.publish(topics["set"], "{bukan-json", qos=0)
            pump(lambda: collector.state_seq > before, 2.0)
            drain(0.5)
            if current_state() != original:
                raise TestFailure(f"JSON rusak diterima: {current_state()}")
            print("OK  JSON rusak: ditolak")

            if on < 4095:
                new_on, new_off = on + 1, off
            elif off > 0:
                new_on, new_off = on, off - 1
            else:
                new_on, new_off = on - 1, off

            before = collector.state_seq
            client.publish(
                topics["set"],
                json.dumps({"on": new_on, "off": new_off}),
                qos=0,
            )
            if not pump(
                lambda: collector.last_state is not None
                and collector.state_seq > before
                and current_state() == (new_on, new_off),
                3.0,
            ):
                raise TestFailure(
                    f"threshold valid on={new_on} off={new_off} tidak diterima"
                )
            print(f"OK  threshold valid: on={new_on} off={new_off} diterima")

    except TestFailure as exc:
        print(f"FAIL: {exc}")
        rc = 1
    finally:
        if original is not None and not args.skip_threshold_write:
            before = collector.state_seq
            try:
                client.publish(
                    topics["set"],
                    json.dumps({"on": original[0], "off": original[1]}),
                    qos=0,
                )
                restored = pump(
                    lambda: collector.last_state is not None
                    and collector.state_seq > before
                    and current_state() == original,
                    3.0,
                )
            except Exception:
                restored = False
            if restored:
                print("OK  threshold dikembalikan")
            else:
                print("WARN gagal mengembalikan threshold")

        try:
            client.disconnect()
        finally:
            client.loop_stop()

    if rc == 0:
        print("PASS: semua pemeriksaan berhasil")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

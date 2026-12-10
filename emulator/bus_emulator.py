import argparse
import json
import math
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

import paho.mqtt.client as mqtt


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_earth = 6_371_000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dl / 2.0) ** 2)
    return 2.0 * r_earth * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return round((math.degrees(math.atan2(x, y)) + 360.0) % 360.0, 1)


def step_point(
    lat: float, lon: float, target_lat: float, target_lon: float, max_step_m: float
) -> Tuple[float, float, bool]:
    dist = haversine_meters(lat, lon, target_lat, target_lon)
    if dist <= max_step_m or dist == 0.0:
        return target_lat, target_lon, True
    ratio = max_step_m / dist
    return lat + (target_lat - lat) * ratio, lon + (target_lon - lon) * ratio, False


STOPS: List[Dict[str, Any]] = [
    {"id": "STOP-01", "name": "ст. м. Лівобережна", "lat": 50.4517, "lon": 30.5982},
    {"id": "STOP-02", "name": "пр. Соборності", "lat": 50.4548, "lon": 30.6065},
    {"id": "STOP-03", "name": "Дарницька площа", "lat": 50.4588, "lon": 30.6234},
]

ROUTE_WAYPOINTS: List[Tuple[float, float]] = [
    (50.4517, 30.5982),
    (50.4532, 30.6024),
    (50.4548, 30.6065),
    (50.4569, 30.6150),
    (50.4588, 30.6234),
    (50.4562, 30.6140),
    (50.4538, 30.6050),
    (50.4517, 30.5982),
]

BUSES_CONFIG: List[Dict[str, Any]] = [
    {"busId": "BUS-101", "routeId": "R-45", "startIdx": 0, "speedKmh": 34.0},
    {"busId": "BUS-102", "routeId": "R-45", "startIdx": 3, "speedKmh": 30.0},
    {"busId": "BUS-103", "routeId": "R-45", "startIdx": 5, "speedKmh": 32.0},
]


class BusEmulator:
    def __init__(self, cfg: Dict[str, Any], host: str, port: int, tick_s: float = 2.0) -> None:
        self.bus_id: str = cfg["busId"]
        self.route_id: str = cfg["routeId"]
        self.base_speed_kmh: float = float(cfg["speedKmh"])
        self.host = host
        self.port = port
        self.tick_s = tick_s

        self.wp_idx: int = int(cfg["startIdx"]) % len(ROUTE_WAYPOINTS)
        self.lat, self.lon = ROUTE_WAYPOINTS[self.wp_idx]
        self.next_wp_idx: int = (self.wp_idx + 1) % len(ROUTE_WAYPOINTS)
        self.doors_open: bool = False
        self.dwell_ticks: int = 0
        self.paused_for_test: bool = False
        self._stop_event = threading.Event()

        self.status_topic = f"transport/buses/{self.bus_id}/status"
        self.telemetry_topic = f"transport/buses/{self.bus_id}/telemetry"

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"bus-emu-{self.bus_id}-{random.randint(100, 999)}",
        )
        lwt_payload = json.dumps(
            {
                "busId": self.bus_id,
                "routeId": self.route_id,
                "status": "offline",
                "reason": "lwt_disconnect",
                "timestamp": utc_now_iso(),
            },
            ensure_ascii=False,
        )
        self.client.will_set(self.status_topic, payload=lwt_payload, qos=1, retain=True)
        self.client.on_connect = self._on_connect

    def _on_connect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None
    ) -> None:
        online_payload = json.dumps(
            {
                "busId": self.bus_id,
                "routeId": self.route_id,
                "status": "online",
                "timestamp": utc_now_iso(),
            },
            ensure_ascii=False,
        )
        client.publish(self.status_topic, payload=online_payload, qos=1, retain=True)
        print(f"[{self.bus_id}] Connected to {self.host}:{self.port} -> online")

    def _compute_arrival_board(self, speed_kmh: float) -> str:
        eff_speed_mps = max(speed_kmh, 15.0) / 3.6
        parts: List[str] = []
        for st in STOPS:
            dist_m = haversine_meters(self.lat, self.lon, st["lat"], st["lon"])
            eta_min = max(1, int(round((dist_m / eff_speed_mps) / 60.0)))
            parts.append(f"{st['name']}: ~{eta_min} хв")
        return " | ".join(parts)

    def _step(self) -> Tuple[float, float]:
        if self.paused_for_test:
            return 0.0, 0.0

        if self.dwell_ticks > 0:
            self.dwell_ticks -= 1
            if self.dwell_ticks == 0:
                self.doors_open = False
            return 0.0, 0.0

        t_lat, t_lon = ROUTE_WAYPOINTS[self.next_wp_idx]
        speed_kmh = round(random.uniform(self.base_speed_kmh - 4.0, self.base_speed_kmh + 4.0), 1)
        step_m = (speed_kmh / 3.6) * self.tick_s * 5.0  # accelerated step for live demo
        hdg = bearing_deg(self.lat, self.lon, t_lat, t_lon)

        new_lat, new_lon, reached = step_point(self.lat, self.lon, t_lat, t_lon, step_m)
        self.lat, self.lon = new_lat, new_lon

        if reached:
            self.wp_idx = self.next_wp_idx
            self.next_wp_idx = (self.wp_idx + 1) % len(ROUTE_WAYPOINTS)
            for st in STOPS:
                if haversine_meters(self.lat, self.lon, st["lat"], st["lon"]) <= 80.0:
                    self.doors_open = True
                    self.dwell_ticks = 2
                    break

        return speed_kmh, hdg

    def run(self) -> None:
        self.client.connect(self.host, self.port, keepalive=15)
        self.client.loop_start()
        try:
            while not self._stop_event.is_set():
                speed_kmh, hdg = self._step()
                if not self.paused_for_test:
                    board_text = self._compute_arrival_board(speed_kmh)
                    payload = {
                        "busId": self.bus_id,
                        "routeId": self.route_id,
                        "timestamp": utc_now_iso(),
                        "lat": round(self.lat, 6),
                        "lon": round(self.lon, 6),
                        "location": f"{round(self.lat, 6)},{round(self.lon, 6)}",
                        "speedKmh": speed_kmh,
                        "heading": hdg,
                        "doorsOpen": self.doors_open,
                        "doorsState": "OPEN" if self.doors_open else "CLOSED",
                        "arrivalBoard": board_text,
                    }
                    self.client.publish(
                        self.telemetry_topic,
                        payload=json.dumps(payload, ensure_ascii=False),
                        qos=0,
                        retain=False,
                    )
                self._stop_event.wait(self.tick_s)
        finally:
            offline_payload = json.dumps(
                {
                    "busId": self.bus_id,
                    "routeId": self.route_id,
                    "status": "offline",
                    "reason": "graceful_shutdown",
                    "timestamp": utc_now_iso(),
                },
                ensure_ascii=False,
            )
            self.client.publish(self.status_topic, payload=offline_payload, qos=1, retain=True)
            time.sleep(0.2)
            self.client.loop_stop()
            self.client.disconnect()

    def stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    parser = argparse.ArgumentParser(description="Public Transport Bus Fleet MQTT Emulator")
    parser.add_argument("--host", default=os.getenv("MQTT_HOST", "localhost"), help="MQTT broker host")
    parser.add_argument("--port", type=int, default=int(os.getenv("MQTT_PORT", "1883")), help="MQTT broker port")
    parser.add_argument("--tick", type=float, default=2.0, help="Publish interval in seconds")
    args = parser.parse_args()

    emulators = [BusEmulator(cfg, args.host, args.port, tick_s=args.tick) for cfg in BUSES_CONFIG]
    threads = [threading.Thread(target=emu.run, daemon=True) for emu in emulators]
    for t in threads:
        t.start()

    print("Bus emulator running (BUS-101, BUS-102, BUS-103). Commands: 'pause <BUS-ID>', 'resume <BUS-ID>', 'q'")
    try:
        while True:
            cmd = input().strip()
            if not cmd:
                continue
            if cmd.lower() in ("q", "quit", "exit"):
                break
            parts = cmd.split()
            if len(parts) == 2 and parts[0].lower() == "pause":
                target = parts[1].upper()
                for emu in emulators:
                    if emu.bus_id == target:
                        emu.paused_for_test = True
                        print(f"[{target}] Telemetry paused (for stale/gap rule testing)")
            elif len(parts) == 2 and parts[0].lower() == "resume":
                target = parts[1].upper()
                for emu in emulators:
                    if emu.bus_id == target:
                        emu.paused_for_test = False
                        print(f"[{target}] Telemetry resumed")
    except KeyboardInterrupt:
        pass
    finally:
        for emu in emulators:
            emu.stop()
        for t in threads:
            t.join(timeout=3.0)


if __name__ == "__main__":
    main()

# import standard libraries
import json
import math
import os
import subprocess
import time

# import web framework and utilities
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import psutil

# import history logger module
try:
    import history_logger
except ImportError:
    from backend import history_logger

# initialize fastapi app
app = FastAPI(title="Node Arbitrator")

# start sqlite background logger on app startup
@app.on_event("startup")
def on_startup():
    try:
        history_logger.start_background_logger()
    except Exception as e:
        print(f"[startup] error starting history logger: {e}")

# enable cross-origin resource sharing
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

# candidate paths for decoder aircraft json output
ADSB_FILEPATHS = [
    "/run/readsb/aircraft.json",
    "/run/dump1090-fa/aircraft.json",
    "/var/run/dump1090-mutability/aircraft.json",
]

# coarse regional reference for range estimation (default: general sf bay area airspace)
# never expose exact station coordinates in api responses
STATION_LAT = float(os.getenv("STATION_LAT", "37.5"))
STATION_LON = float(os.getenv("STATION_LON", "-122.1"))


# calculate haversine distance between two points in nautical miles
def calc_distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    # earth radius in nautical miles
    r_nm = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    # haversine formula rounded to whole nm to prevent trilateration of physical receiver location
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return round(2 * r_nm * math.atan2(math.sqrt(a), math.sqrt(1 - a)))


# read cpu temperature from linux thermal zone in celsius
def getCPUTemp() -> float:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        return 0.0


# check if rtl-sdr usb tuner is connected via sysfs
def is_sdr_hardware_connected() -> bool:
    usb_dir = "/sys/bus/usb/devices"
    if not os.path.exists(usb_dir):
        return False

    # scan usb devices for realtek rtl2832u/2838 vendor and product ids
    for dev in os.listdir(usb_dir):
        vendor_file = os.path.join(usb_dir, dev, "idVendor")
        product_file = os.path.join(usb_dir, dev, "idProduct")

        if os.path.exists(vendor_file) and os.path.exists(product_file):
            try:
                with open(vendor_file, "r") as vf, open(product_file, "r") as pf:
                    vendor = vf.read().strip()
                    product = pf.read().strip()
                    if vendor == "0bda" and product in ("2838", "2832"):
                        return True
            except Exception:
                continue
    return False


# inspect hardware presence, decoder process, and json freshness
def check_receiver_status():
    hardware_present = is_sdr_hardware_connected()
    decoder_names = {"readsb", "dump1090", "dump1090-fa"}

    # check if any supported decoder process is running
    process_running = any(
        p.info["name"] in decoder_names
        for p in psutil.process_iter(["name"])
    )

    # tuner hardware is missing
    if not hardware_present:
        return "DISCONNECTED", "receiver missing // hardware unplugged"

    # decoder process is not running
    if not process_running:
        return "STANDBY", "receiver parked // low power standby"

    # check freshness of decoded aircraft json buffer
    found_any = False
    for path in ADSB_FILEPATHS:
        if os.path.exists(path):
            found_any = True
            file_age_sec = time.time() - os.path.getmtime(path)
            if file_age_sec < 5:
                return "ONLINE", "receiver active // no issues"

    if found_any:
        return "DEGRADED", "receiver stale // no recent frames"

    # decoder is running but file has not yet been written
    return "INITIALIZING", "receiver attempting lock // please wait"


# telemetry vitals endpoint for host metrics
@app.get("/api/telemetry")
def get_telemetry():
    # sample cpu, memory, disk, network, and uptime
    cpu_percent = psutil.cpu_percent(interval=None)
    cpu_per_core = psutil.cpu_percent(interval=None, percpu=True)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    uptime_sec = time.time() - psutil.boot_time()

    # read current cpu frequency
    try:
        freq = psutil.cpu_freq()
        cpu_freq_mhz = round(freq.current) if freq else 0
    except Exception:
        cpu_freq_mhz = 0

    # read system 1m, 5m, 15m load averages
    try:
        load_1m, load_5m, load_15m = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        load_1m, load_5m, load_15m = 0.0, 0.0, 0.0

    return {
        "status": "ONLINE",
        "hostname": "arbitrator",
        "cpu_usage_pct": cpu_percent,
        "cpu_per_core": cpu_per_core,
        "cpu_freq_mhz": cpu_freq_mhz,
        "cpu_temp_c": getCPUTemp(),
        "load_avg": [load_1m, load_5m, load_15m],
        "memory_used_pct": mem.percent,
        "memory_used_mb": round(mem.used / (1024 * 1024)),
        "memory_total_mb": round(mem.total / (1024 * 1024)),
        "disk_used_pct": disk.percent,
        "disk_used_gb": round(disk.used / (1024 ** 3), 1),
        "disk_total_gb": round(disk.total / (1024 ** 3), 1),
        "net_sent_mb": round(net.bytes_sent / (1024 * 1024), 1),
        "net_recv_mb": round(net.bytes_recv / (1024 * 1024), 1),
        "process_count": len(psutil.pids()),
        "uptime_hours": round(uptime_sec / 3600, 2),
    }


# toggle readsb systemd service on or off (restricted to localhost or admin token)
@app.post("/api/receiver/toggle")
def toggle_receiver(request: Request):
    # verify request origin or admin token to prevent unauthorized hardware shutdown
    admin_token = os.getenv("ARBITRATOR_ADMIN_TOKEN")
    auth_header = request.headers.get("X-Admin-Token")
    client_ip = request.client.host if request.client else ""

    is_local = client_ip in ("127.0.0.1", "::1", "localhost")
    is_authorized = bool(admin_token and auth_header == admin_token)

    if not is_local and not is_authorized:
        raise HTTPException(
            status_code=403,
            detail="Receiver hardware control is restricted. Local host access or admin token required.",
        )

    # abort if sdr dongle is not plugged in
    if not is_sdr_hardware_connected():
        raise HTTPException(
            status_code=400,
            detail="SDR hardware is unplugged. Connect the USB tuner first.",
        )

    status, _ = check_receiver_status()
    target_action = "stop" if status in ("ONLINE", "INITIALIZING", "DEGRADED") else "start"

    # execute systemctl command
    try:
        subprocess.run(
            ["sudo", "systemctl", target_action, "readsb"],
            check=True,
            timeout=10,
        )
        time.sleep(0.4)
        new_status, new_msg = check_receiver_status()
        return {
            "success": True,
            "action": target_action,
            "status": new_status,
            "status_message": new_msg,
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to {target_action} readsb: {str(e)}",
        )


# live aircraft transponder telemetry endpoint
@app.get("/api/aircraft")
def get_aircraft():
    status, status_msg = check_receiver_status()

    # station coordinates are intentionally omitted from public response
    response = {
        "status": status,
        "status_message": status_msg,
        "source": "sdr_receiver",
        "total_tracked": 0,
        "unique_today": history_logger.get_unique_airframes_count(),
        "aircraft": [],
    }

    # do not read json files if receiver is offline or standby
    if status not in ("ONLINE", "DEGRADED"):
        return response

    # locate and read the freshest aircraft json file
    for path in ADSB_FILEPATHS:
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    data = json.load(f)

                    # parse and filter active aircraft with coordinates
                    aircraft = [
                        {
                            "hex": str(a.get("hex") or "UNKNOWN"),
                            "flight": str(a.get("flight") or "").strip(),
                            "squawk": (str(a.get("squawk")).strip().zfill(4) if a.get("squawk") is not None and str(a.get("squawk")).strip() not in ("", "----", "None") else "----"),
                            "alt_baro": (
                                0 if a.get("alt_baro") == "ground" else a.get("alt_baro")
                            ),
                            "vert_rate": a.get("baro_rate") or 0,
                            "selected_alt": a.get("nav_altitude_mcp"),
                            "speed": a.get("gs"),
                            "track": a.get("track"),
                            "lat": a.get("lat"),
                            "lon": a.get("lon"),
                            "distance_nm": calc_distance_nm(
                                STATION_LAT, STATION_LON, a.get("lat"), a.get("lon")
                            ),
                            "rssi": a.get("rssi"),
                            "seen_sec": a.get("seen") or 0,
                            # icao aircraft type code if provided by readsb
                            "type": a.get("t") or a.get("type") or "",
                        }
                        for a in data.get("aircraft", [])
                        if a.get("lat") and a.get("lon") and (a.get("seen") is None or a.get("seen") < 30)
                    ]

                    response["total_tracked"] = len(aircraft)
                    response["aircraft"] = aircraft
                    # record aircraft batch to sqlite database
                    try:
                        history_logger.log_aircraft_batch(aircraft)
                    except Exception as log_err:
                        print(f"[main] history log error: {log_err}")
                    return response
            except Exception as e:
                response["status"] = "ERROR"
                response["status_message"] = f"BUFFER READ ERROR: {str(e)}"
                return response

    return response


# historical sqlite database statistics endpoint
@app.get("/api/history")
def get_history():
    try:
        return history_logger.get_history_stats()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database query error: {str(e)}")


# static files handler with cache-busting headers
class CachedStaticFiles(StaticFiles):
    def is_not_modified(self, response_headers, request_headers) -> bool:
        return False

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        # disable client caching so ui updates immediately
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response


# mount frontend directory for static html/js/css assets
frontend_path = os.path.join(os.path.dirname(__file__), "../frontend")
if os.path.exists(frontend_path):
    app.mount("/", CachedStaticFiles(directory=frontend_path, html=True), name="static")

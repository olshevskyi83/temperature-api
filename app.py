#!/usr/bin/env python3

import json
import subprocess
import threading
import time
from typing import Any

from flask import Flask, jsonify

app = Flask(__name__)


# Homepage має декілька карток, які одночасно звертаються до API.
# Щоб не запускати багато паралельних ipmitool, зберігаємо результат у кеші.
CACHE_TTL_SECONDS = 30

sensor_cache: dict[str, Any] | None = None
sensor_cache_time = 0.0
sensor_cache_lock = threading.Lock()


def run_command(command: list[str], timeout: int = 30) -> str:
    """
    Run a system command and return stdout.
    """
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )

    return result.stdout


def get_lm_sensor_data() -> dict[str, Any]:
    """
    Read lm-sensors output in JSON format.
    """
    output = run_command(["sensors", "-j"], timeout=10)
    return json.loads(output)


def find_lm_temperatures(
    data: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Extract all temperature input values from lm-sensors JSON.
    """
    temperatures: list[dict[str, Any]] = []

    for chip_name, chip_data in data.items():
        if not isinstance(chip_data, dict):
            continue

        for sensor_name, sensor_data in chip_data.items():
            if not isinstance(sensor_data, dict):
                continue

            for key, value in sensor_data.items():
                if not key.endswith("_input"):
                    continue

                if not isinstance(value, (int, float)):
                    continue

                temperatures.append(
                    {
                        "chip": chip_name,
                        "sensor": sensor_name,
                        "temperature": round(float(value), 1),
                    }
                )

    return temperatures


def find_first_sensor(
    values: list[dict[str, Any]],
    *,
    chip_prefix: str | None = None,
    sensor_name: str | None = None,
) -> dict[str, Any] | None:
    """
    Find the first matching lm-sensors temperature.
    """
    for item in values:
        if chip_prefix is not None:
            if not str(item["chip"]).startswith(chip_prefix):
                continue

        if sensor_name is not None:
            if item["sensor"] != sensor_name:
                continue

        return item

    return None


def get_smart_temperature(device: str) -> float | None:
    """
    Read SATA SSD temperature through SMART.
    """
    try:
        output = run_command(
            [
                "sudo",
                "/usr/sbin/smartctl",
                "-A",
                device,
            ],
            timeout=15,
        )

        for line in output.splitlines():
            if "Temperature_Celsius" not in line:
                continue

            parts = line.split()

            if not parts:
                continue

            try:
                return round(float(parts[-1]), 1)
            except ValueError:
                continue

    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
    ):
        pass

    return None


def get_ipmi_output() -> str:
    """
    Read all IPMI hardware sensors once.
    """
    return run_command(
        [
            "sudo",
            "/usr/bin/ipmitool",
            "sensor",
        ],
        timeout=45,
    )


def parse_ipmi_sensor(
    output: str,
    sensor_name: str,
    expected_unit: str,
) -> float | None:
    """
    Read the first numeric IPMI sensor with an exact name and unit.

    Discrete duplicate entries are ignored because their unit does not
    match degrees C, RPM, Watts or Volts.
    """
    for line in output.splitlines():
        columns = [column.strip() for column in line.split("|")]

        if len(columns) < 3:
            continue

        name = columns[0]
        value_text = columns[1]
        unit = columns[2]

        if name != sensor_name:
            continue

        if expected_unit.lower() not in unit.lower():
            continue

        if value_text.lower() == "na":
            return None

        try:
            return round(float(value_text), 1)
        except ValueError:
            return None

    return None


def get_ipmi_sensor_records(output: str) -> dict[str, dict[str, str]]:
    """Return usable PSU sensor readings by exact sensor name.

    ``ipmitool sensor`` emits name, measured value, unit, status and then
    thresholds. Several SDRs repeat a name with a discrete value after the
    populated measurement, so a valid RPM/Watts record must win.
    """
    records: dict[str, dict[str, str]] = {}

    for line in output.splitlines():
        columns = [column.strip() for column in line.split("|")]

        if len(columns) < 4:
            continue

        name = columns[0]
        value = columns[1]
        unit = columns[2]

        record = {
            "value": value,
            "unit": unit,
            "status": columns[3],
        }

        def is_numeric_measurement(candidate: dict[str, str]) -> bool:
            if candidate["unit"].lower() not in {"rpm", "watts"}:
                return False
            try:
                float(candidate["value"])
            except ValueError:
                return False
            return True

        previous = records.get(name)
        numeric_measurement = is_numeric_measurement(record)
        previous_numeric_measurement = (
            previous is not None and is_numeric_measurement(previous)
        )
        if previous is None or (
            numeric_measurement and not previous_numeric_measurement
        ):
            records[name] = record

    return records


def get_psu_fan_display(
    records: dict[str, dict[str, str]],
    psu_number: int,
) -> tuple[str, str]:
    """Return a display value and explicit state for one PSU fan.

    Power and presence determine whether a PSU is active or installed but
    inactive. Fan status is used to distinguish a faulty active PSU from an
    inactive one; a critical fan status alone is not treated as inactivity.
    """
    fan = records.get(f"FAN PSU{psu_number}")
    power = records.get(f"PSU{psu_number} Power")
    presence = records.get(f"PSU{psu_number} Presence")

    def numeric_value(
        record: dict[str, str] | None,
        expected_unit: str,
    ) -> float | None:
        if (
            record is None
            or record["unit"].lower() != expected_unit.lower()
            or record["value"].lower() == "na"
        ):
            return None

        try:
            return float(record["value"])
        except ValueError:
            return None

    presence_text = (
        f'{presence["value"]} {presence["status"]}'.lower()
        if presence
        else ""
    )
    # Some BMCs expose the optional discrete presence sensor as ``0x00``
    # even while the PSU is installed and producing valid readings.  Treat
    # only explicit textual absence as contradictory hardware evidence; the
    # fan and power sensors are authoritative when presence metadata is
    # missing or ambiguous.
    presence_absent = any(
        marker in presence_text
        for marker in (
            "absent",
            "not present",
            "no presence",
        )
    )
    if presence_absent:
        return "Absent", "absent"

    if fan is None and power is None:
        return "Unavailable", "unavailable"

    power_value = numeric_value(power, "Watts")
    fan_value = numeric_value(fan, "RPM")
    fan_status = fan["status"].lower() if fan else ""

    if power_value is not None and power_value <= 0:
        return "Inactive", "inactive"

    if fan_value is None:
        return "Unavailable", "unavailable"

    if fan_value > 0 and fan_status not in {
        "cr",
        "lcr",
        "nc",
        "critical",
        "fault",
    }:
        return f"{round(fan_value)} RPM", "active"

    if power_value is not None and power_value > 0:
        return "Faulty", "faulty"

    return "Unavailable", "unavailable"


def get_psu_numeric_reading(
    records: dict[str, dict[str, str]],
    sensor_name: str,
    expected_unit: str,
) -> float | None:
    """Return a numeric reading from the normalized PSU SDR records."""
    record = records.get(sensor_name)
    if (
        record is None
        or record["unit"].lower() != expected_unit.lower()
        or record["value"].lower() == "na"
    ):
        return None

    try:
        return round(float(record["value"]), 1)
    except ValueError:
        return None


def get_all_ipmi_fans(
    output: str,
) -> list[dict[str, Any]]:
    """
    Return all numeric RPM fan sensors.
    """
    fans: list[dict[str, Any]] = []

    for line in output.splitlines():
        columns = [column.strip() for column in line.split("|")]

        if len(columns) < 4:
            continue

        name = columns[0]
        value_text = columns[1]
        unit = columns[2]
        status = columns[3]

        if "RPM" not in unit:
            continue

        if value_text.lower() == "na":
            continue

        try:
            rpm = round(float(value_text))
        except ValueError:
            continue

        fans.append(
            {
                "name": name,
                "rpm": rpm,
                "status": status,
            }
        )

    return fans



def get_nvidia_gpu_data() -> dict[str, Any]:
    fields = [
        "gpu", "gpu_load", "gpu_memory_used",
        "gpu_memory_total", "gpu_power",
        "gpu_power_limit", "gpu_fan",
        "gpu_power_default"
    ]

    data = dict.fromkeys(fields)
    data["gpu_memory_percent"] = None

    try:
        output = run_command([
            "/usr/bin/nvidia-smi",
            "--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,power.limit,fan.speed,power.default_limit",
            "--format=csv,noheader,nounits"
        ], timeout=5)

        values = output.strip().splitlines()[0].split(",")

        for key, value in zip(fields, values):
            try:
                data[key] = float(value.strip())
            except ValueError:
                pass

        used = data["gpu_memory_used"]
        total = data["gpu_memory_total"]

        if used is not None and total:
            data["gpu_memory_percent"] = round(
                used / total * 100, 2
            )

    except (OSError, subprocess.SubprocessError, IndexError):
        pass

    return data


def collect_temperatures() -> dict[str, Any]:
    """
    Collect all hardware information.

    This function is called only when the cache needs to be refreshed.
    """
    lm_data = get_lm_sensor_data()
    lm_values = find_lm_temperatures(lm_data)

    cpu_sensor = find_first_sensor(
        lm_values,
        chip_prefix="coretemp",
        sensor_name="Package id 0",
    )

    if cpu_sensor is None:
        cpu_values = [
            item
            for item in lm_values
            if str(item["chip"]).startswith("coretemp")
        ]

        if cpu_values:
            cpu_sensor = max(
                cpu_values,
                key=lambda item: item["temperature"],
            )

    pch_sensor = find_first_sensor(
        lm_values,
        chip_prefix="pch_",
    )

    gpu_sensor = find_first_sensor(
        lm_values,
        chip_prefix="nouveau",
        sensor_name="temp1",
    )

    ram_values = [
        item["temperature"]
        for item in lm_values
        if str(item["chip"]).startswith("jc42")
    ]

    ram_temperature = (
        round(max(ram_values), 1)
        if ram_values
        else None
    )

    # Важливо: ipmitool запускається лише один раз за один збір даних.
    ipmi_output = get_ipmi_output()
    ipmi_records = get_ipmi_sensor_records(ipmi_output)
    psu1_fan_display, psu1_fan_state = get_psu_fan_display(
        ipmi_records,
        1,
    )
    psu2_fan_display, psu2_fan_state = get_psu_fan_display(
        ipmi_records,
        2,
    )

    result: dict[str, Any] = {
        "status": "ok",
        "cache_status": "fresh",
        "collected_at": int(time.time()),

        # Main temperatures
        "cpu": (
            cpu_sensor["temperature"]
            if cpu_sensor
            else None
        ),
        "pch": (
            pch_sensor["temperature"]
            if pch_sensor
            else None
        ),
        "gpu": (
            gpu_sensor["temperature"]
            if gpu_sensor
            else None
        ),
        "ram": ram_temperature,

        # SSD temperatures
        "ssd_system": get_smart_temperature("/dev/sda"),
        "ssd_backup": get_smart_temperature("/dev/sdb"),

        # Environment and motherboard
        "ambient": parse_ipmi_sensor(
            ipmi_output,
            "Ambient",
            "degrees C",
        ),
        "systemboard": parse_ipmi_sensor(
            ipmi_output,
            "Systemboard",
            "degrees C",
        ),

        # Memory
        "mem_a": parse_ipmi_sensor(
            ipmi_output,
            "MEM A",
            "degrees C",
        ),
        "mem_b": parse_ipmi_sensor(
            ipmi_output,
            "MEM B",
            "degrees C",
        ),

        # Power supply temperatures
        "psu1_inlet": parse_ipmi_sensor(
            ipmi_output,
            "PSU1 Inlet",
            "degrees C",
        ),
        "psu2_inlet": parse_ipmi_sensor(
            ipmi_output,
            "PSU2 Inlet",
            "degrees C",
        ),
        "psu1_temp": parse_ipmi_sensor(
            ipmi_output,
            "PSU1",
            "degrees C",
        ),
        "psu2_temp": parse_ipmi_sensor(
            ipmi_output,
            "PSU2",
            "degrees C",
        ),

        # Fans
        "fan1_sys": parse_ipmi_sensor(
            ipmi_output,
            "FAN1 SYS",
            "RPM",
        ),
        "fan2_sys": parse_ipmi_sensor(
            ipmi_output,
            "FAN2 SYS",
            "RPM",
        ),
        "fan_psu1": get_psu_numeric_reading(
            ipmi_records,
            "FAN PSU1",
            "RPM",
        ),
        "fan_psu2": get_psu_numeric_reading(
            ipmi_records,
            "FAN PSU2",
            "RPM",
        ),
        "fan_psu1_display": psu1_fan_display,
        "fan_psu2_display": psu2_fan_display,
        "psu1_fan_state": psu1_fan_state,
        "psu2_fan_state": psu2_fan_state,

        # Power consumption
        "psu1_power": get_psu_numeric_reading(
            ipmi_records,
            "PSU1 Power",
            "Watts",
        ),
        "psu2_power": get_psu_numeric_reading(
            ipmi_records,
            "PSU2 Power",
            "Watts",
        ),
        "total_power": parse_ipmi_sensor(
            ipmi_output,
            "Total Power",
            "Watts",
        ),
        "total_power_out": parse_ipmi_sensor(
            ipmi_output,
            "Total Power Out",
            "Watts",
        ),

        # Voltages
        "voltage_12v": parse_ipmi_sensor(
            ipmi_output,
            "MAIN 12V",
            "Volts",
        ),
        "voltage_5v": parse_ipmi_sensor(
            ipmi_output,
            "MAIN 5V",
            "Volts",
        ),
        "voltage_3v3": parse_ipmi_sensor(
            ipmi_output,
            "MAIN 3.3V",
            "Volts",
        ),
        "battery_3v": parse_ipmi_sensor(
            ipmi_output,
            "BATT 3.0V",
            "Volts",
        ),

        # Diagnostic data
        "fans": get_all_ipmi_fans(ipmi_output),
        "all_temperatures": lm_values,
    }

    gpu_data = get_nvidia_gpu_data()

    if gpu_data["gpu"] is None:
        gpu_data["gpu"] = result["gpu"]

    result.update(gpu_data)

    return result


@app.get("/")
def index():
    return jsonify(
        {
            "service": "temperature-api",
            "status": "ok",
            "endpoints": {
                "health": "/health",
                "temperatures": "/temperatures",
            },
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
        }
    )


@app.get("/health")
def health():
    return jsonify(
        {
            "status": "ok",
            "cache_available": sensor_cache is not None,
        }
    )


@app.get("/temperatures")
def temperatures():
    """
    Return cached sensor data.

    Only one request may refresh the hardware data at a time.
    Other simultaneous Homepage requests wait and then receive the same cache.
    """
    global sensor_cache
    global sensor_cache_time

    now = time.monotonic()

    if (
        sensor_cache is not None
        and now - sensor_cache_time < CACHE_TTL_SECONDS
    ):
        cached_result = dict(sensor_cache)
        cached_result["cache_status"] = "cached"
        return jsonify(cached_result)

    with sensor_cache_lock:
        now = time.monotonic()

        # Another request may have refreshed the cache while this
        # request was waiting for the lock.
        if (
            sensor_cache is not None
            and now - sensor_cache_time < CACHE_TTL_SECONDS
        ):
            cached_result = dict(sensor_cache)
            cached_result["cache_status"] = "cached"
            return jsonify(cached_result)

        try:
            result = collect_temperatures()

            sensor_cache = result
            sensor_cache_time = time.monotonic()

            return jsonify(result)

        except subprocess.TimeoutExpired:
            if sensor_cache is not None:
                stale_result = dict(sensor_cache)
                stale_result["cache_status"] = "stale"
                stale_result["last_error"] = (
                    "Hardware sensor command timed out"
                )
                return jsonify(stale_result)

            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Hardware sensor command timed out",
                    }
                ),
                504,
            )

        except subprocess.CalledProcessError as exc:
            error_message = (
                exc.stderr.strip()
                if exc.stderr
                else "Hardware sensor command failed"
            )

            if sensor_cache is not None:
                stale_result = dict(sensor_cache)
                stale_result["cache_status"] = "stale"
                stale_result["last_error"] = error_message
                return jsonify(stale_result)

            return (
                jsonify(
                    {
                        "status": "error",
                        "message": error_message,
                    }
                ),
                500,
            )

        except json.JSONDecodeError:
            if sensor_cache is not None:
                stale_result = dict(sensor_cache)
                stale_result["cache_status"] = "stale"
                stale_result["last_error"] = (
                    "Invalid JSON returned by sensors"
                )
                return jsonify(stale_result)

            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Invalid JSON returned by sensors",
                    }
                ),
                500,
            )

        except FileNotFoundError as exc:
            if sensor_cache is not None:
                stale_result = dict(sensor_cache)
                stale_result["cache_status"] = "stale"
                stale_result["last_error"] = str(exc)
                return jsonify(stale_result)

            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Command not found: {exc}",
                    }
                ),
                500,
            )

        except Exception as exc:
            if sensor_cache is not None:
                stale_result = dict(sensor_cache)
                stale_result["cache_status"] = "stale"
                stale_result["last_error"] = str(exc)
                return jsonify(stale_result)

            return (
                jsonify(
                    {
                        "status": "error",
                        "message": str(exc),
                    }
                ),
                500,
            )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5055,
        debug=False,
        threaded=True,
    )

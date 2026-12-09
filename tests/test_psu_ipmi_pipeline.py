import unittest
from unittest.mock import patch

import app


REAL_IPMI_OUTPUT = """\
FAN PSU1   | 2000.000 | RPM      | ok     | na | 480.000 | na | na | na | na
FAN PSU2   | 0.000    | RPM      | cr     | na | 480.000 | na | na | na | na
PSU1 Power | 27.000   | Watts    | ok     | na | na      | na | na | na | na
PSU2 Power | 0.000    | Watts    | ok     | na | na      | na | na | na | na
FAN PSU1   | 0x1      | discrete | 0x0180 | na | na      | na | na | na | na
FAN PSU2   | 0x8      | discrete | 0x0880 | na | na      | na | na | na | na
"""


class PsuIpmiPipelineTests(unittest.TestCase):
    def test_real_sensor_output_reaches_api_fields_without_discrete_overwrite(self):
        app.sensor_cache = None
        app.sensor_cache_time = 0.0
        nvidia_data = {
            key: None
            for key in (
                "gpu", "gpu_load", "gpu_memory_used", "gpu_memory_total",
                "gpu_power", "gpu_power_limit", "gpu_fan", "gpu_power_default",
            )
        }
        nvidia_data["gpu_memory_percent"] = None

        with patch.object(app, "get_lm_sensor_data", return_value={}), \
             patch.object(app, "get_smart_temperature", return_value=None), \
             patch.object(app, "get_nvidia_gpu_data", return_value=nvidia_data), \
             patch.object(app, "get_ipmi_output", return_value=REAL_IPMI_OUTPUT):
            response = app.app.test_client().get("/temperatures")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["fan_psu1"], 2000.0)
        self.assertEqual(payload["fan_psu1_display"], "2000 RPM")
        self.assertEqual(payload["psu1_fan_state"], "active")
        self.assertEqual(payload["fan_psu2"], 0.0)
        self.assertEqual(payload["fan_psu2_display"], "Inactive")
        self.assertEqual(payload["psu2_fan_state"], "inactive")


if __name__ == "__main__":
    unittest.main()

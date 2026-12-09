import unittest

from app import get_psu_fan_display


class PsuFanClassificationTests(unittest.TestCase):
    def test_observed_readings_classify_psu1_active_and_psu2_inactive(self):
        records = {
            "FAN PSU1": {"value": "2000.0", "unit": "RPM", "status": "ok"},
            "PSU1 Power": {"value": "27.0", "unit": "Watts", "status": "ok"},
            # The BMC's optional discrete value is ambiguous, not absence.
            "PSU1 Presence": {"value": "0x00", "unit": "discrete", "status": "ok"},
            "FAN PSU2": {"value": "0.0", "unit": "RPM", "status": "cr"},
            "PSU2 Power": {"value": "0.0", "unit": "Watts", "status": "ok"},
        }

        self.assertEqual(get_psu_fan_display(records, 1), ("2000 RPM", "active"))
        self.assertEqual(get_psu_fan_display(records, 2), ("Inactive", "inactive"))

    def test_missing_presence_metadata_does_not_override_active_readings(self):
        records = {
            "FAN PSU1": {"value": "2000.0", "unit": "RPM", "status": "ok"},
            "PSU1 Power": {"value": "27.0", "unit": "Watts", "status": "ok"},
        }

        self.assertEqual(get_psu_fan_display(records, 1), ("2000 RPM", "active"))

    def test_explicit_absence_and_fault_remain_distinct(self):
        absent = {
            "PSU1 Presence": {"value": "Absent", "unit": "discrete", "status": "ok"},
        }
        faulty = {
            "FAN PSU1": {"value": "2000.0", "unit": "RPM", "status": "cr"},
            "PSU1 Power": {"value": "27.0", "unit": "Watts", "status": "ok"},
        }

        self.assertEqual(get_psu_fan_display(absent, 1), ("Absent", "absent"))
        self.assertEqual(get_psu_fan_display(faulty, 1), ("Faulty", "faulty"))


if __name__ == "__main__":
    unittest.main()

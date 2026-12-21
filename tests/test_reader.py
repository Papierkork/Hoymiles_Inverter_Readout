import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from webapp import HoymilesReader


class HoymilesReaderTests(unittest.TestCase):
    def test_reader_uses_library_methods_and_converts_response(self):
        reader = HoymilesReader("192.0.2.1", "192.0.2.2")
        info = type("Info", (), {
            "timestamp": round(time.time()),
            "dtu_info": type("DtuInfo", (), {"dfs": 0, "enc_rand": b"1234567890123456"})(),
        })()
        raw = type("Raw", (), {})()
        with patch("webapp.DTU") as dtu_class, patch(
            "webapp.is_encrypted_dtu", return_value=False
        ), patch("webapp.MessageToDict", return_value={"dtuPower": "300"}):
            dtu = dtu_class.return_value
            dtu.async_app_information_data = AsyncMock(return_value=info)
            dtu.async_get_real_data_new = AsyncMock(return_value=raw)
            result = asyncio.run(reader._read_async())

        self.assertEqual(result, {"dtuPower": "300"})
        dtu.async_app_information_data.assert_awaited_once()
        dtu.async_get_real_data_new.assert_awaited_once()
        self.assertLessEqual(abs(dtu.dtu_time_offset), 1)
        self.assertFalse(dtu.is_encrypted)
        self.assertEqual(dtu.enc_rand, b"1234567890123456")


if __name__ == "__main__":
    unittest.main()

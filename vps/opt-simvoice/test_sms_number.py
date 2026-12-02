"""发短信时的号码归一化：手机号补国家码，服务号 / 短号原样保留（不然和来信分成两个对话）。"""
import unittest

from server import normalize_sms_number as norm


class SmsNumberTest(unittest.TestCase):
    def test_china_mobile_and_landline_get_country_code(self):
        self.assertEqual(norm('13800138000', '460'), '+8613800138000')
        self.assertEqual(norm('138 0013 8000', '460'), '+8613800138000')
        self.assertEqual(norm('01012345678', '460'), '+861012345678')

    def test_china_service_numbers_stay_raw(self):
        for number in ('10010', '10086', '95588', '12306', '1065596130', '106907796295598'):
            self.assertEqual(norm(number, '460'), number)

    def test_plus_numbers_unchanged(self):
        self.assertEqual(norm('+8613800138000', '460'), '+8613800138000')
        self.assertEqual(norm('+14165551234', '460'), '+14165551234')

    def test_north_america(self):
        self.assertEqual(norm('4165551234', '302'), '+14165551234')
        self.assertEqual(norm('24273', '302'), '24273')          # 短码

    def test_unknown_country_and_garbage(self):
        self.assertIsNone(norm('4165551234', None))
        self.assertIsNone(norm('', '460'))
        self.assertIsNone(norm('abc', '460'))


if __name__ == '__main__':
    unittest.main()

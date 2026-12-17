import unittest
from unittest.mock import patch

import mime_recovery


class DisabledMimeRecoveryTests(unittest.TestCase):
    def test_direct_calls_stop_before_accessing_the_registry(self):
        for operation in (mime_recovery.begin, mime_recovery.capture_applied, mime_recovery.restore):
            with self.subTest(operation=operation.__name__), \
                    patch.object(mime_recovery.registry, 'acquire') as acquire:
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    operation()
                acquire.assert_not_called()


if __name__ == '__main__':
    unittest.main()

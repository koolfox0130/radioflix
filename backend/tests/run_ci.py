"""Run the offline suite and enforce its CI skip policy."""
import sys
import unittest
from pathlib import Path


DRIVER_MODULE = "test_rfriends_driver."
EXPECTED_SKIPS = {
    (
        "test_timefree.PHPTimefreeTests.test_real_downloader_with_offline_boundaries",
        "isolated PHP/source not configured",
    ),
}


class CIResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions, verbosity):
        super().__init__(stream, descriptions, verbosity)
        self.passed_driver_tests = set()

    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id().startswith(DRIVER_MODULE):
            self.passed_driver_tests.add(test.id())


def main():
    tests = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent))
    result = unittest.TextTestRunner(verbosity=2, resultclass=CIResult).run(tests)
    unexpected_skips = [
        (test.id(), reason)
        for test, reason in result.skipped
        if (test.id(), reason) not in EXPECTED_SKIPS
    ]
    for test_id, reason in unexpected_skips:
        print(f"Unexpected skip: {test_id}: {reason}", file=sys.stderr)
    driver_count = len(result.passed_driver_tests)
    print(f"PHP driver tests passed: {driver_count} (minimum: 10)")
    return 0 if result.wasSuccessful() and not unexpected_skips and driver_count >= 10 else 1


if __name__ == "__main__":
    sys.exit(main())

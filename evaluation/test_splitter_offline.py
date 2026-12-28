"""Explicit optional-dependency acceptance; never downloaded during this run."""
import os
import unittest
from unittest.mock import patch
from .guard import install_offline_guard


def main():
    os.environ['RAG_TEST_SPLITTER']='1'
    attempts=install_offline_guard()
    with patch('socket.has_ipv6',False):
        suite=unittest.defaultTestLoader.loadTestsFromName('tests.test_splitter_candidate')
        planned=suite.countTestCases()
        result=unittest.TextTestRunner(verbosity=2).run(suite)
    print('OFFLINE_NETWORK_ATTEMPTS',len(attempts))
    return 0 if result.wasSuccessful() and result.testsRun==planned>0 and not result.skipped and not attempts else 1


if __name__=='__main__':raise SystemExit(main())

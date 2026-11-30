def pytest_configure(config):
    config.addinivalue_line("markers", "network: read-only calls to the real HashKey Chain testnet (skipped offline)")

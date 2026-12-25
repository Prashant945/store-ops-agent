"""Transport retries only explicit rate limits. Never replay ambiguous purchases."""

import time


def request(client, log, method, path, body):
    for attempt in range(4):
        start = time.monotonic()
        response = client.request(method, path, json=body)
        log(
            "http",
            method=method,
            path=path,
            status=response.status_code,
            ms=round(1000 * (time.monotonic() - start)),
        )
        if response.status_code != 429 or attempt == 3:
            response.raise_for_status()
            return response.json()
        time.sleep(max(float(response.headers.get("Retry-After", 0)), 0.25 * 2**attempt))
    return None

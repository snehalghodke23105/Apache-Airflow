import threading

from airflow.api_fastapi.app import create_auth_manager, purge_cached_app


def test_auth_manager_is_singleton_across_threads():
    """
    Ensure auth manager initialization is thread-safe and
    concurrent calls return the same instance.
    """
    purge_cached_app()

    instances = []
    errors = []

    def target():
        try:
            instances.append(create_auth_manager())
        except Exception as exc:  # pragma: no cover - safety net
            errors.append(exc)

    threads = [threading.Thread(target=target) for _ in range(10)]

    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # No errors during concurrent initialization
    assert not errors

    # All threads received the same auth manager instance
    assert len(instances) == 10
    assert len({id(instance) for instance in instances}) == 1

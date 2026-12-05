import asyncio

from blackthorn.colab_accounts import ColabAccounts


class Store:
    def __init__(self):
        self.values = {}

    async def get_setting(self, key):
        return self.values.get(key, "")

    async def set_setting(self, key, value):
        self.values[key] = value


def test_summary_never_returns_the_oauth_token():
    store = Store()
    store.values["colab_accounts"] = (
        '[{"id":"a1","label":"one","email":"a@example.com","status":"connected",'
        '"token":"secret-refresh-token","active":false,"runtime":{"state":"not_started"}}]'
    )
    manager = ColabAccounts(store, root="/tmp/blackthorn-colab-test")
    summary = asyncio.run(manager.summary())
    assert summary["connected"] == 1
    assert summary["active"] is None
    assert summary["accounts"][0]["email"] == "a@example.com"
    assert "token" not in summary["accounts"][0]
    assert "secret-refresh-token" not in repr(summary)


def test_remove_deletes_only_the_named_account():
    store = Store()
    store.values["colab_accounts"] = (
        '[{"id":"a1","label":"one","status":"connected","token":"t1"},'
        '{"id":"a2","label":"two","status":"connected","token":"t2"}]'
    )
    manager = ColabAccounts(store, root="/tmp/blackthorn-colab-test")
    asyncio.run(manager.remove("a1"))
    assert [row["id"] for row in asyncio.run(manager.list())] == ["a2"]


def test_hydrate_publishes_a_persisted_serving_endpoint(monkeypatch):
    store = Store()
    store.values["colab_accounts"] = (
        '[{"id":"a1","label":"one","status":"connected","token":"t1","active":true,'
        '"runtime":{"state":"serving","base_url":"https://colab.example",'
        '"model":"orcarouter/Qwen3.8-27B-Uncensored"}}]'
    )
    manager = ColabAccounts(store, root="/tmp/blackthorn-colab-test")

    async def alive(_url, timeout=8.0):
        return True

    monkeypatch.setattr(manager, "_endpoint_alive", alive)
    asyncio.run(manager.hydrate())
    assert manager.colab_live is True
    assert manager.url == "https://colab.example"
    assert manager.model == "orcarouter/Qwen3.8-27B-Uncensored"


def test_hydrate_does_not_advertise_a_dead_endpoint(monkeypatch):
    store = Store()
    store.values["colab_accounts"] = (
        '[{"id":"a1","label":"one","status":"connected","token":"t1","active":true,'
        '"runtime":{"state":"serving","base_url":"https://dead.example"}}]'
    )
    manager = ColabAccounts(store, root="/tmp/blackthorn-colab-test")

    async def dead(_url, timeout=8.0):
        return False

    monkeypatch.setattr(manager, "_endpoint_alive", dead)
    asyncio.run(manager.hydrate())
    assert manager.colab_live is False
    assert manager.live_endpoints == {}

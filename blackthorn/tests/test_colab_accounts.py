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

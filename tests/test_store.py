import asyncio

from nonebot.adapters.minecraft.store import ResultStore
import pytest


@pytest.mark.asyncio
async def test_result_store_fetch_result():
    store = ResultStore()
    seq = store.get_seq()
    store.register("Server", seq)

    fetch_task = asyncio.create_task(store.fetch("Server", seq, 1))
    await asyncio.sleep(0)

    result = {"echo": str(seq), "status": "OK", "data": {"message": "pong"}}
    store.add_result(result, "Server")
    store.add_result(result, "Server")

    assert await fetch_task == result
    store.discard("Server", seq)
    assert ("Server", seq) not in store._futures


@pytest.mark.asyncio
async def test_result_store_fetch_timeout_cleans_future():
    store = ResultStore()
    seq = store.get_seq()
    store.register("Server", seq)

    with pytest.raises(asyncio.TimeoutError):
        await store.fetch("Server", seq, 0.01)

    store.discard("Server", seq)
    assert ("Server", seq) not in store._futures


@pytest.mark.asyncio
async def test_result_store_ignores_unknown_echo_and_other_bot():
    store = ResultStore()
    seq = store.get_seq()
    store.register("Server", seq)

    fetch_task = asyncio.create_task(store.fetch("Server", seq, 1))
    await asyncio.sleep(0)

    store.add_result({"echo": "unknown", "status": "OK"}, "Server")
    store.add_result({"echo": str(seq + 1), "status": "OK"}, "Server")
    store.add_result({"echo": str(seq), "status": "OK", "data": "spoofed"}, "OtherServer")

    assert not fetch_task.done()

    fetch_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetch_task
    store.discard("Server", seq)
    assert ("Server", seq) not in store._futures

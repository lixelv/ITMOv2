"""Стенд для эксперимента ReAct: проверяет утверждения adr.md о timeout и пуле потоков.

Время сжато в 10 раз: 1 с на стенде соответствует 10 с из REL-1.
Запуск: python probe.py {validation|trickle|deadline|pool-a|pool-b|pool-limited}
Нужны: fastapi, uvicorn, httpx. Внешняя сеть не используется.
"""
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

DEADLINE = 1.0  # REL-1: 10 с
HANG = 3.0  # провайдер завис дольше дедлайна
CLIENTS = 60  # tests_load.md, «Перегрузка пула потоков»
LLM_SLOTS = 20


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app: FastAPI) -> str:
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="critical"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    return f"http://127.0.0.1:{port}"


def trickle_provider() -> str:
    """HTTP-провайдер, который шлёт по байту каждые 0,2 с в течение 3 с."""
    listener = socket.create_server(("127.0.0.1", 0))

    def run() -> None:
        while True:
            conn, _ = listener.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n")
            try:
                for _ in range(15):
                    time.sleep(0.2)
                    conn.sendall(b"x")
            except OSError:
                pass
            conn.close()

    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}"


def validation() -> None:
    class ReviewRequest(BaseModel):
        diff: str

    app = FastAPI()

    @app.post("/dict")
    def as_dict(payload: dict) -> dict:
        return {"comment": payload["diff"]}

    @app.post("/schema")
    def as_schema(payload: ReviewRequest) -> dict:
        return {"ok": True}

    url = serve(app)
    for path in ("/dict", "/schema"):
        r = httpx.post(url + path, json={})
        print(f"POST {path} {{}} -> {r.status_code} {r.text}")


def trickle() -> None:
    url = trickle_provider()
    start = time.monotonic()
    try:
        result = f"HTTP {httpx.get(url, timeout=httpx.Timeout(DEADLINE)).status_code}"
    except httpx.TimeoutException as exc:
        result = type(exc).__name__
    print(f"httpx.Timeout({DEADLINE}) -> {result} за {time.monotonic() - start:.2f} с")


def deadline() -> None:
    url = trickle_provider()
    pool = ThreadPoolExecutor(max_workers=1)
    start = time.monotonic()
    future = pool.submit(httpx.get, url, timeout=httpx.Timeout(DEADLINE))
    try:
        future.result(timeout=DEADLINE)
        result = "ответ"
    except FutureTimeout:
        result = "дедлайн"
    print(f"общий дедлайн {DEADLINE} с -> {result} за {time.monotonic() - start:.2f} с")
    print(f"вызов провайдера ещё выполняется: {future.running()}")


def pool_load(mode: str) -> None:
    app = FastAPI()
    pool = ThreadPoolExecutor(max_workers=CLIENTS if mode == "b" else LLM_SLOTS)
    slots = threading.BoundedSemaphore(LLM_SLOTS)
    lock = threading.Lock()
    active = peak = 0

    def llm() -> None:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(HANG)
        with lock:
            active -= 1

    @app.post("/api/reviews")
    def review() -> JSONResponse:
        if mode == "a":
            llm()
            return JSONResponse({}, 200)
        if mode == "limited" and not slots.acquire(blocking=False):
            return JSONResponse({"error": {"code": "llm_busy"}}, 503)
        future = pool.submit(llm)
        if mode == "limited":
            future.add_done_callback(lambda _: slots.release())
        try:
            future.result(timeout=DEADLINE)
        except FutureTimeout:
            return JSONResponse({"error": {"code": "llm_timeout"}}, 504)
        return JSONResponse({}, 200)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    url = serve(app)
    results: list = []

    def client() -> None:
        start = time.monotonic()
        r = httpx.post(url + "/api/reviews", timeout=30)
        results.append((r.status_code, time.monotonic() - start))

    threads = [threading.Thread(target=client) for _ in range(CLIENTS)]
    for t in threads:
        t.start()
    time.sleep(0.4)
    start = time.monotonic()
    httpx.get(url + "/health", timeout=30)
    health_s = time.monotonic() - start
    for t in threads:
        t.join()
    codes = {c: sum(1 for x, _ in results if x == c) for c in sorted({x for x, _ in results})}
    print(f"режим {mode}: {CLIENTS} клиентов, коды {codes}")
    print(f"/health: {health_s:.2f} с; самый долгий ответ: {max(s for _, s in results):.2f} с")
    print(f"одновременных вызовов LLM, максимум: {peak}")


if __name__ == "__main__":
    modes = {
        "validation": validation,
        "trickle": trickle,
        "deadline": deadline,
        "pool-a": lambda: pool_load("a"),
        "pool-b": lambda: pool_load("b"),
        "pool-limited": lambda: pool_load("limited"),
    }
    if len(sys.argv) != 2 or sys.argv[1] not in modes:
        sys.exit(__doc__)
    modes[sys.argv[1]]()

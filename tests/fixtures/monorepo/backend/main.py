import os

import redis
from fastapi import FastAPI

app = FastAPI()
cache = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"))


@app.get("/")
def index():
    return {"hits": cache.incr("hits")}

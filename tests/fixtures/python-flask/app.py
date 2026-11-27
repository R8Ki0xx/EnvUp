import os

import redis
from flask import Flask

app = Flask(__name__)
cache = redis.Redis(host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", "6379")))


@app.get("/")
def index():
    return {"hits": cache.incr("hits")}

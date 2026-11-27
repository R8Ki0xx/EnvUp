const express = require("express");
const Redis = require("ioredis");

const app = express();
const redis = new Redis(process.env.REDIS_URL || "redis://localhost:6379");
const secret = process.env.SESSION_SECRET;

app.get("/", async (req, res) => {
  const hits = await redis.incr("hits");
  res.json({ hits, configured: Boolean(secret) });
});

app.listen(process.env.PORT || 4000, () => console.log("listening"));

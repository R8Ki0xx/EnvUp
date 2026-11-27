const express = require("express");
const mongoose = require("mongoose");

const app = express();
mongoose.connect(process.env.MONGODB_URI).catch((err) => console.error(err.message));
app.get("/", (req, res) => res.json({ state: mongoose.connection.readyState }));
app.listen(3000);

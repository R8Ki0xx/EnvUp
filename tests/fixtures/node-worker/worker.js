setInterval(() => console.log("tick", process.env.WORKER_NAME || "worker"), 2000);

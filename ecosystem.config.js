const path = require("path");

module.exports = {
  apps: [
    {
      name: "oryxgate",
      script: path.join(__dirname, ".venv/bin/uvicorn"),
      args: "app.main:app --host 127.0.0.1 --port 8003 --proxy-headers --no-access-log", // Binds to localhost for Nginx reverse-proxy (keep 1 worker for in-memory cache)
      cwd: __dirname,
      interpreter: "none",
      env_file: path.join(__dirname, ".env"),
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000
    }
  ]
};
